"""Independent Pi-only queue worker: python -m ai_assistant.pi_worker.

Run from backend with the AI writer's isolated runtime configuration. This
process never consumes AiAgentJobs or AiWorkflowRuns and never replays POSTs
whose outcome was not durably recorded.
"""
import base64
from datetime import timedelta
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "teruisi_backend.settings")

STATE_POLL_TRANSIENT_BACKOFFS = (0.4, 1.0, 2.0)


def _verify_state_poll_retry_invariants(op, expected_event_seq, stopped):
    """Re-verify DB operation/session invariants before retrying a strictly read-only `state` poll."""
    if stopped.is_set() or not op.lease_token:
        return False
    from django.utils import timezone
    from .pi_models import PiOperation, PiSession
    live_op = PiOperation.objects.filter(pk=op.pk).first()
    live_session = PiSession.objects.filter(pk=op.session_id).first()
    if live_op is None or live_session is None:
        return False
    return (
        live_op.status in {"running", "canceling"}
        and live_op.lease_token == op.lease_token
        and live_op.lease_expires_at is not None
        and live_op.lease_expires_at > timezone.now()
        and live_session.status not in {"frozen", "closed", "unknown"}
        and live_session.epoch == op.epoch
        and live_session.generation == op.generation
        and live_session.active_operation_id == op.id
        and live_session.runner_event_seq == expected_event_seq
    )


def ensure_loop_connection(stopped):
    """Retry only a pure connection timeout before any queue work begins."""
    from django.db import OperationalError, connections
    from psycopg.errors import ConnectionTimeout

    connection = connections["default"]
    for attempt in range(4):
        if stopped.is_set():
            return False
        connecting = connection.connection is None
        try:
            connection.ensure_connection()
        except OperationalError as error:
            # An established connection or initialization failure may have
            # effects; neither can be treated as an unstarted connection.
            if (not connecting or connection.connection is not None
                    or not isinstance(error.__cause__, ConnectionTimeout) or attempt == 3):
                raise
            if stopped.wait(2**attempt):  # At most three retries: 1, 2, 4 seconds.
                return False
        else:
            return not stopped.is_set()


def identity(op):
    return {"operationId": op.id, "ownerId": op.session.owner_email, "conversationId": op.session_id,
        "epoch": op.epoch, "generation": op.generation, "seq": op.seq}


def native_admission(op):
    from .pi_native import admission
    return admission(op)


def runner_dispatch(op, command, payload, *, request_id=None, terminal_control=False, freeze_on_unknown=True):
    from django.utils import timezone
    from .pi_models import PiDispatch, PiOperation
    from .pi_gateway import freeze
    from . import pi_transport, pi_service as service
    from .policy import AiError, canonical, digest, mutation, uid
    request = {**identity(op), "command": command, "payload": payload}
    request_id = request_id or command
    binding = digest(request)
    with mutation():
        current = PiOperation.objects.get(pk=op.pk)
        if terminal_control:
            from sales.auth import Principal
            from .policy import current_principal
            principal = current_principal(Principal(op.session.owner_email, op.session.owner_email, op.actor_role,
                json.loads(op.scope_json)), write=True, background=True)
            session = service.get_session(op.session_id, principal, lock=True)
            if (session.epoch, session.generation) != (op.epoch, op.generation) or session.status == "frozen":
                raise AiError("旧环境控制已隔离", "pi_tree_fenced", 403)
        else:
            service.principal_for(current)
        if command == "prompt" and current.cancel_requested:
            raise AiError("Pi 已在首次模型派发前停止", "pi_canceled_before_prompt", 409)
        prior = PiDispatch.objects.filter(operation=op, kind="runner:"+command, request_id=request_id).first()
        if prior:
            # create/prompt/abort/ack are each dispatched at most once. A sent
            # record after process death is not proof of non-delivery.
            if prior.request_digest != binding or prior.status != "completed":
                raise AiError("PiRunner 派发已受理且结果未知", "pi_dispatch_unknown", 409)
            if prior.error_code == "workspace_native_image_upgrade_required":
                from .pi_transport import NativeImageUpgradeRequired
                raise NativeImageUpgradeRequired()
            if prior.error_code == "pi_compact_create_rejected":
                from .pi_transport import CompactCreateRejected
                raise CompactCreateRejected()
            if prior.error_code == "pi_session_limit":
                raise pi_transport.SessionLimitRejected()
            if prior.error_code == "pi_session_creating":
                from .pi_transport import SessionCreatingRejected
                raise SessionCreatingRejected()
            from .secrets import decrypt
            return json.loads(decrypt(json.loads(prior.response_json)["encryptedRunnerResponse"]))
        dispatch = PiDispatch.objects.create(id=uid("pi-dispatch"), operation=op, kind="runner:"+command,
            request_id=request_id, request_digest=binding, status="sent")
    try:
        result = pi_transport.command(request)
        with mutation():
            from .secrets import encrypt
            dispatch.status, dispatch.response_json, dispatch.completed_at = "completed", canonical({"encryptedRunnerResponse": encrypt(canonical(result))}), timezone.now()
            dispatch.save()
        return result
    except Exception as error:
        from .pi_transport import NativeImageUpgradeRequired, CompactCreateRejected, SessionCreatingRejected
        if isinstance(error, (NativeImageUpgradeRequired, CompactCreateRejected, pi_transport.SessionLimitRejected, SessionCreatingRejected)):
            with mutation():
                dispatch.status, dispatch.error_code, dispatch.response_json, dispatch.completed_at = "completed", error.code, canonical({"rejected": True, "code": error.code}), timezone.now()
                dispatch.save()
            raise
        with mutation():
            dispatch.status, dispatch.error_code, dispatch.completed_at = "unknown", getattr(error, "code", "pi_runner_unknown"), timezone.now()
            dispatch.save()
        # Task brief item 3 (prewarm): a prewarm create's own failure/unknown
        # must never freeze the session -- the user has not sent anything
        # yet, and freezing here would turn an invisible backend optimization
        # into a visible, user-facing "已隔离会话". freeze_on_unknown=False is
        # only ever passed by claim_prewarm() below; every other caller keeps
        # the original freezing behavior unchanged.
        if freeze_on_unknown:
            freeze(op, getattr(error, "code", "pi_runner_unknown"))
        raise


def claim():
    from django.utils import timezone
    from .pi_models import PiOperation, PiSession, PiDispatch
    from . import pi_service as service
    from .policy import AiError, mutation, uid, canonical, digest
    with mutation():
        # Expired work is frozen in place. There is no automatic recovery claim.
        for old in PiOperation.objects.select_for_update().filter(status__in=["running", "canceling"], lease_expires_at__lt=timezone.now()):
            old.status, old.error_code, old.capability_hash = "unknown", "pi_worker_lost", ""
            old.save(update_fields=["status", "error_code", "capability_hash"])
            service.request_freeze(old)
            session = PiSession.objects.select_for_update().get(pk=old.session_id)
            session.status = "unknown"
            session.save(update_fields=["status"])
            service.event(session, "error", {"code": "pi_worker_lost", "status": "unknown"}, old)
            from .pi_models import PiControl
            PiControl.objects.filter(operation=old, status__in=["prepared", "queued", "sent", "accepted"]).update(status="unknown", error_code="pi_worker_lost")
            # G2 (reviewer finding, 2026-12-07): a lease-expired op can never
            # reach "succeeded" (the only outcome _settle_codex_follow_up
            # resumes a queued follow-up on), so a message queued behind it
            # must be discarded with a notice instead of silently lost.
            # G-pi-cost (2026-12-07 review): `old` is already the exact
            # operation whose payload_json carries "engine" whenever
            # pi_service.prompt() created it -- reading it here is the same
            # answer engine_for(session) would compute (every seq on a
            # session always agrees on one engine) without that function's
            # own extra PiOperation/PiEvent query, which would otherwise run
            # and find nothing on every single Pi session's lease-expiry
            # (prompt() only ever queues a Codex follow-up when
            # engine=="codex"). A workspace:* control op has no "engine" key
            # at all (Pi-only path), so .get("engine") on one of those is
            # None, never "codex" -- discard is correctly skipped there too.
            if json.loads(old.payload_json or "{}").get("engine") == "codex":
                service.discard_codex_follow_up(old, "原任务已超时", session=session)
        from .configuration import resolve_model
        from .model_capabilities import options
        excluded = []
        while True:
            op = PiOperation.objects.select_for_update().filter(status="queued").exclude(pk__in=excluded).order_by("created_at", "id").first()
            if not op:
                return None
            from .pi_native import runnable
            if not runnable(op):
                excluded.append(op.id)
                continue
            try:
                model = resolve_model(op.model_id)
                if model.version != op.model_version:
                    raise AiError("模型版本已变化", "pi_model_changed", 409)
                budget = options(model)["taskTimeoutMs"]
                if type(budget) is not int or not 1 <= budget <= 2**53-1:
                    raise AiError("模型任务时限无效", "pi_model_configuration", 400)
            except (AiError, ValueError, TypeError) as error:
                # No dispatch has occurred: this is a definite configuration
                # failure, not an unknown POST. Do not poison the FIFO queue.
                op.status, op.error_code = "failed", getattr(error, "code", "pi_model_configuration")
                op.save(update_fields=["status", "error_code"])
                session = PiSession.objects.select_for_update().get(pk=op.session_id)
                session.status, session.active_operation_id = "idle", ""
                session.save(update_fields=["status", "active_operation_id"])
                service.event(session, "error", {"code": op.error_code, "status": "failed"}, op)
                # G2 (reviewer finding, 2026-12-07): same as the lease-expired
                # branch above -- op is now terminally "failed" before ever
                # running, so any Codex follow-up queued behind it must be
                # discarded with a notice rather than left to wait forever.
                # G-pi-cost (2026-12-07 review): same reasoning as the
                # lease-expired branch above -- read "engine" off this exact
                # operation's own payload_json instead of a second
                # engine_for(session) query.
                if json.loads(op.payload_json or "{}").get("engine") == "codex":
                    service.discard_codex_follow_up(op, "本轮失败：" + op.error_code, session=session)
                continue
            break
        op.status, op.lease_token, op.lease_expires_at = "running", uid("pi-lease"), timezone.now()+timedelta(seconds=120)
        op.save(update_fields=["status", "lease_token", "lease_expires_at"])
        started = timezone.now()
        deadline = {"startedAt": started.isoformat(), "deadlineAt": str(int(started.timestamp()*1000)+budget),
            "deadlineUnit": "unix_milliseconds_decimal", "taskTimeoutMs": budget}
        PiDispatch.objects.create(id=uid("pi-deadline"), operation=op, kind="control:deadline", request_id="deadline",
            request_digest=digest(deadline), response_json=canonical(deadline), status="completed", completed_at=started)
        session = PiSession.objects.select_for_update().get(pk=op.session_id)
        session.status = "running"
        session.save(update_fields=["status"])
        service.event(session, "status", {"status": "running"}, op)
        return op


PREWARM_DISPATCH_KIND = "prewarm:request"
PREWARM_SENT_LOST_SECONDS = 120  # 2 minutes (review fix item 9).
PREWARM_STALE_EXECUTE_SECONDS = 120  # 2 minutes (review suggestion).


def _recover_lost_prewarm_dispatches():
    """Review fix (item 9): a worker killed between claim_prewarm() marking
    a dispatch "sent" and execute_prewarm() ever resolving it would
    otherwise leave that row "sent" forever -- no later claim_prewarm()
    pass can see it (its own filter is status="prepared" only), and every
    reader that treats a prewarm:request dispatch as "still pending/
    unresolved" (this module's own skip-eligibility counts, pi_context.
    blockers(), pi_workspace.eligible()/_quarantine_blocker -- the latter
    three now explicitly exclude prewarm:request regardless of status, see
    their own call sites, but create_session()'s own admission count does
    not and must still eventually stop counting a truly abandoned attempt)
    would see it stuck mid-flight indefinitely.

    Treated as "unknown-safe", not "unknown": the Runner side's own
    create() already handles every half-made environment shape a prewarm
    attempt could have left behind (the existing-session wait/no-op
    branches, and the narrow discard-and-rebuild exception for a last_seq
    ==0 prewarm that ends up 'unknown') -- there is nothing left for
    Django to clean up here beyond closing out this one dispatch row, and
    doing so can never corrupt a real user-visible outcome since prewarm
    never touches session.status/active_operation_id or writes a PiEvent.
    """
    from django.utils import timezone
    from .pi_models import PiDispatch
    from .policy import canonical, mutation
    now = timezone.now()
    with mutation():
        # Review fix round 3 (S1): filtered in Python against the real
        # claim time (_prewarm_claimed_at, stored in response_json by
        # claim_prewarm() itself) rather than created_at at the query
        # level -- status="sent" rows are always few (at most one per
        # in-flight prewarm create), so this never scans anything of a
        # size that matters.
        for dispatch in PiDispatch.objects.select_for_update().filter(
                kind=PREWARM_DISPATCH_KIND, status="sent"):
            if now - _prewarm_claimed_at(dispatch) <= timedelta(seconds=PREWARM_SENT_LOST_SECONDS):
                continue
            dispatch.status, dispatch.response_json, dispatch.completed_at = (
                "completed", canonical({"skipped": True, "reason": "prewarm_worker_lost"}), now)
            dispatch.save(update_fields=["status", "response_json", "completed_at"])


def claim_prewarm():
    """Task brief item 3: claims one PiDispatch(kind="prewarm:request",
    status="prepared") -- the Runner-side todo pi_service.create_session
    (item 2) leaves behind for a session that was admitted for pre-warm --
    under select_for_update, same FIFO discipline as claim()'s own queued
    PiOperation scan. Marks it "sent" (claimed) before returning so a second
    worker pass (or a second worker process) can never pick up the same row
    twice; execute_prewarm() below always resolves it to a terminal status
    ("completed" or "unknown", the only two PiDispatch.status values besides
    prepared/sent) no matter how it ends.

    First recovers any dispatch stuck "sent" past PREWARM_SENT_LOST_SECONDS
    (review fix item 9: a worker killed mid-dispatch) before scanning for
    new "prepared" work.

    Returns the claimed PiDispatch (with its operation already selected),
    or None if there is no prewarm work pending.
    """
    from django.utils import timezone
    from .pi_models import PiDispatch
    from .policy import canonical, mutation
    _recover_lost_prewarm_dispatches()
    with mutation():
        dispatch = PiDispatch.objects.select_for_update().select_related("operation", "operation__session").filter(
            kind=PREWARM_DISPATCH_KIND, status="prepared").order_by("created_at", "id").first()
        if not dispatch:
            return None
        # Review fix round 3 (S1): the 2-minute staleness/lost thresholds
        # must measure from when this row was actually *claimed*, not from
        # dispatch.created_at (set back at create_session() time, before
        # this dispatch was ever picked up -- a slow queue plus a slow but
        # genuinely still-in-flight Runner create could together exceed 2
        # minutes measured from created_at while the create itself has only
        # been running a fraction of that). No new column is available
        # (migrations are out of scope here) -- response_json is unused
        # while status=="prepared"/"sent" (only ever written at a terminal
        # transition otherwise), so the claim timestamp is stored there;
        # claimed_at()/_recover_lost_prewarm_dispatches below read it back
        # with created_at as the fallback for a row claimed before this fix
        # shipped (response_json still "{}" from create_session()).
        dispatch.status, dispatch.response_json = "sent", canonical({"claimedAt": timezone.now().isoformat()})
        dispatch.save(update_fields=["status", "response_json"])
        return dispatch


def _prewarm_claimed_at(dispatch):
    """Review fix round 3 (S1): see claim_prewarm()'s own comment on why
    this is stored in response_json instead of created_at/a new column.
    Falls back to created_at for a row claimed before this fix shipped
    (response_json still the "{}" create_session() default) or any other
    shape this can't parse -- never raises, since this only ever feeds a
    staleness check that must fail safe (treat as "just claimed", not
    stale) rather than crash the worker loop on a row this old.
    """
    try:
        value = json.loads(dispatch.response_json or "{}").get("claimedAt")
        if isinstance(value, str):
            from django.utils.dateparse import parse_datetime
            parsed = parse_datetime(value)
            if parsed is not None:
                return parsed
    except (ValueError, TypeError):
        pass
    return dispatch.created_at


def _finish_prewarm_dispatch(dispatch, *, status, response):
    from django.utils import timezone
    from .policy import canonical, mutation
    with mutation():
        dispatch.status, dispatch.response_json, dispatch.completed_at = status, canonical(response), timezone.now()
        dispatch.save(update_fields=["status", "response_json", "completed_at"])


def execute_prewarm(dispatch):
    """Task brief item 3: runs the one Runner `create` call a prewarm
    session actually needs, with no gateway capability and no model bound
    (prewarm never talks to a model) -- just an admission fence and an
    empty skill selection, exactly like a signed-but-unprompted environment
    the Runner can idle-stop and reclaim like any other.

    Pre-checks (task brief): the session must not be frozen, its epoch/
    generation must be unchanged since the prewarm operation was created,
    and operation_seq must still be exactly 1 (no real prompt has started
    racing this prewarm). Any of these failing, or the dispatched `create`
    itself failing/unknown, resolves the dispatch as a known, terminal
    "skipped" outcome -- never raises, never freezes the session (this
    function's own runner_dispatch call always passes
    freeze_on_unknown=False), and never writes a PiEvent (prewarm stays
    invisible in the ordinary timeline, same as create_session's own
    comment on this).

    Review fix (item 3): this function's own PiDispatch(kind="prewarm:
    request") row is always resolved to "completed" with a descriptive
    skip reason -- never "unknown" -- regardless of whether the
    underlying Runner `create` call itself succeeded, failed with a known
    rejection, or failed unknown. "unknown" on *this* bookkeeping row would
    otherwise make pi_context.blockers()/pi_workspace.eligible()/
    _quarantine_blocker all see this session's own operations as having an
    unresolved dispatch forever (those three now separately exclude any
    dispatch under an environment:prewarm operation regardless of status,
    see their own call sites -- this additional fix keeps the row itself
    honest for anything that does not apply that exclusion, e.g. a future
    reader, or the create_session() admission count in
    _prewarm_eligible()). The real outcome of the Runner `create` call
    itself is never hidden -- it is still fully recorded on the separate
    runner:create PiDispatch row runner_dispatch() itself writes
    (freeze_on_unknown=False there, so a genuinely unknown Runner outcome
    still never freezes the session, but is not lost either).

    Review suggestion: skips (marks completed/stale, dispatches nothing)
    if this dispatch has already sat "sent" past
    PREWARM_STALE_EXECUTE_SECONDS by the time this function actually gets
    to run it -- defense in depth alongside claim_prewarm()'s own recovery
    sweep for the same staleness, covering the case where this function is
    called directly (e.g. a retry) long after it was claimed. Measured
    from the real claim time (review fix round 3, S1: see claim_prewarm()
    and _prewarm_claimed_at()'s own comments for why dispatch.created_at
    alone is the wrong reference point here), not dispatch.created_at.
    """
    from django.utils import timezone
    from .pi_models import PiSession
    from . import pi_service as service
    op = dispatch.operation
    if timezone.now() - _prewarm_claimed_at(dispatch) > timedelta(seconds=PREWARM_STALE_EXECUTE_SECONDS):
        _finish_prewarm_dispatch(dispatch, status="completed", response={"skipped": True, "reason": "prewarm_dispatch_stale"})
        return
    try:
        session = PiSession.objects.get(pk=op.session_id)
    except PiSession.DoesNotExist:
        _finish_prewarm_dispatch(dispatch, status="completed", response={"skipped": True, "reason": "session_missing"})
        return
    if (session.status == "frozen" or session.epoch != op.epoch or session.generation != op.generation
            or session.operation_seq != 1):
        _finish_prewarm_dispatch(dispatch, status="completed", response={"skipped": True, "reason": "prewarm_superseded"})
        return
    # Release-order safety (backend-driven pre-warm): a combined release
    # deploys Django before the Runner's own PiNative upgrade (tools/
    # publish-prepared-main.mjs's own apply order -- DeployApp runs before
    # UpgradePi). During that window this exact (new) Django code can run
    # against the still-old Runner, whose create() unconditionally reads
    # payload['gateway'] at the end of building a fresh session -- a
    # prewarm create (no gateway at all) would raise KeyError there, after
    # already building a real container, and leave the workspace stuck
    # 'unknown' for the user's own real first prompt (the old Runner has
    # no F1-style self-heal for that shape). Checked fresh on every call
    # (prewarm runs once per session, never a hot path) rather than
    # cached -- pi_transport.runner_supports() fails toward "skip" on any
    # doubt (old Runner, unreachable Runner, malformed response alike),
    # so this can only ever turn a would-be prewarm into a plain skip,
    # never block or freeze the ordinary create/prompt path.
    from . import pi_transport
    if not pi_transport.runner_supports("prewarm"):
        _finish_prewarm_dispatch(dispatch, status="completed", response={"skipped": True, "reason": "runner_prewarm_unsupported"})
        return
    payload = json.loads(op.payload_json)
    engine = payload.get("engine", "pi")
    try:
        create_payload = {"admission": native_admission(op), "skillIds": [], "skillVersion": os.getenv("PI_SKILL_VERSION", "1.0.0"),
            "engine": engine, "prewarm": True}
        runner_dispatch(op, "create", create_payload, request_id="prewarm-create", terminal_control=True, freeze_on_unknown=False)
        _finish_prewarm_dispatch(dispatch, status="completed", response={"skipped": False})
    except Exception as error:
        # Task brief item 3 / review fix item 3: any dispatch failure here
        # (known rejection or genuinely unknown Runner outcome alike) only
        # ever marks this one bookkeeping dispatch row "completed" with a
        # skip reason -- the real cause is already recorded on the separate
        # runner:create dispatch row runner_dispatch() itself wrote, with
        # freeze_on_unknown=False so it never froze the session either way.
        # The session itself is left exactly as create_session made it:
        # idle, no active operation, ready for a real first prompt to create
        # its own environment normally through the ordinary claim()/perform()
        # path -- a failed prewarm is purely a missed optimization, never a
        # user-visible failure.
        logging.getLogger(__name__).info(
            "pi_worker prewarm create failed for session %s, operation %s: %s", op.session_id, op.id,
            getattr(error, "code", type(error).__name__))
        _finish_prewarm_dispatch(dispatch, status="completed", response={"skipped": True, "reason": "prewarm_create_failed"})


PREWARM_IDLE_CLEANUP_SECONDS = 900  # 15 minutes (task brief item 5).


PREWARM_CLEANUP_DISPATCH_KIND = "prewarm:cleanup"
PREWARM_CLEANUP_REQUEST_ID = "cleanup"


def _unprompted_prewarm_sessions(idle_since):
    from django.db.models import F
    from .pi_models import PiSession, PiDispatch
    # Review fix round 3 (F1): a session this sweep already visited to a
    # terminal outcome must never be reselected. A dedicated dispatch kind
    # (never written by anything but _mark_prewarm_cleanup_done below,
    # unique per (prewarm_op, kind, request_id) the same way every other
    # PiDispatch identity is) is independent of prewarm:request's own
    # status -- the previous attempt used prewarm:request's own status/
    # error_code as the marker, but execute_prewarm() (review round 2's
    # own fix #3) always resolves prewarm:request to "completed" on every
    # outcome, so that marker could never actually be written once a
    # prewarm had already run: the session was cleaned every single sweep
    # pass (generation +1, a fresh control:rotate dispatch, every time).
    #
    # Review fix round 4 (F1 residual): that marker alone was not enough --
    # a dispose that itself failed/raised (Runner restarted mid-dispose,
    # a transport timeout, etc.) used to leave this session un-marked (see
    # cleanup_idle_unprompted_prewarm_sessions's own except branch, now
    # fixed to always mark too) while session.generation had *already*
    # been bumped and saved before the dispose was even attempted -- every
    # later sweep pass matched this same session again, bumped generation
    # a second time, and sent a second real dispose, unboundedly. Excluding
    # by generation=F("pioperation__generation") is the second,
    # independent half of the fix: once a session's generation has moved
    # past its own prewarm operation's generation (which only ever happens
    # inside this same function's caller, right before the dispose
    # attempt), it can never be reselected again regardless of whether the
    # marker write itself also succeeds -- two different ways the same
    # invariant is enforced, not just one.
    cleaned_session_ids = PiDispatch.objects.filter(
        kind=PREWARM_CLEANUP_DISPATCH_KIND, request_id=PREWARM_CLEANUP_REQUEST_ID
    ).values_list("operation__session_id", flat=True)
    return PiSession.objects.filter(status="idle", operation_seq=1, updated_at__lt=idle_since,
        generation=F("pioperation__generation"), pioperation__seq=1, pioperation__kind="environment:prewarm"
    ).exclude(id__in=cleaned_session_ids)


def _mark_prewarm_cleanup_done(prewarm_op, *, disposed):
    """Review fix round 3 (F1): durable, idempotent, independent-of-
    prewarm:request marker that this sweep has already finished with this
    prewarm (whether or not a real Runner environment was ever disposed --
    see `disposed`) -- _unprompted_prewarm_sessions() above excludes any
    session whose prewarm operation carries this exact (kind, request_id),
    so a session is ever visited to completion by this sweep at most once,
    independent of whatever prewarm:request's own status/error_code is by
    the time this runs. get_or_create on the same (operation, kind,
    request_id) triple every other PiDispatch identity already uses for
    exactly-once semantics -- a second call for the same prewarm_op (e.g.
    a racing second worker process) is a no-op, never a duplicate row
    (the unique constraint would reject one anyway).
    """
    from django.utils import timezone
    from .pi_models import PiDispatch
    from .policy import canonical, digest, mutation, uid
    with mutation():
        PiDispatch.objects.get_or_create(operation=prewarm_op, kind=PREWARM_CLEANUP_DISPATCH_KIND,
            request_id=PREWARM_CLEANUP_REQUEST_ID,
            defaults={"id": uid("pi-prewarm-cleanup"), "request_digest": digest({"operation": prewarm_op.id}),
                "status": "completed", "response_json": canonical({"disposed": disposed}), "completed_at": timezone.now()})


def _prewarm_create_actually_registered(prewarm_op):
    """Review fix round 3 (F2): true only when the Runner genuinely has a
    live session for this prewarm -- its own runner:create dispatch
    (request_id="prewarm-create", the exact one execute_prewarm() sends)
    completed with no error_code. A known rejection (session_limit,
    session_creating, etc.) or a genuinely unknown transport failure both
    still leave this dispatch row either "completed" with a non-empty
    error_code or "unknown" -- in either case the Runner's own create()
    never actually built a session for this workspace_key, so a `dispose`
    command against it would hit session_unavailable (Runner: "no
    session for this key") and leave a *second*, independently-cached
    PiDispatch (dispose_environment's own control:rotate row, keyed by
    the generation this sweep is about to bump to) stuck "unknown" --
    exactly the row the user's own first real prompt would later find and
    trip pi_cleanup_unknown on, freezing a session over a prewarm attempt
    it never even knew existed. Checked instead of ever attempting the
    dispose for this shape.

    Known, documented leak (review fix round 4): "completed with no
    error_code" is read off Django's own dispatch row, which only
    reaches that state if the Runner's *response* to the original
    `create` actually made it back here. pi_transport.command's own
    transport-failure branch (OSError/http.client.HTTPException, e.g. a
    connection dropped or timed out after the request was already sent)
    marks runner:create "unknown" by way of runner_dispatch's own generic
    except branch -- but the Runner itself may well have already received
    that request and built a real container before the response was
    lost. _prewarm_create_actually_registered() returns False for this
    shape (same as a genuine create failure), so this sweep never
    disposes it and never bumps generation -- deliberately: Django cannot
    tell this case apart from a real failure without asking the Runner,
    and the narrower, already-covered risk of doing so wrongly (freezing
    a real prompt over a prewarm dispose race) outweighs this one. The
    container itself is not abandoned forever even so: Broker.monitor()'s
    own idle-stop still applies to it like any other session once it
    looks unused (min(idleSeconds, 600) for a session still carrying
    prewarmUnprompted, pi_runner/server.py), and a later real create() on
    the same workspace_key either reclaims it normally (if it is stopped
    with no retainedShell marker) or, if it is still unknown with
    last_seq==0, qualifies for create()'s own narrow discard-and-rebuild
    exception. Only the container's own idle-stop-then-reclaim window
    (up to ~10 minutes, not indefinite) is the actual gap this leaves --
    not a permanent leak -- and it is accepted here rather than having
    this sweep itself probe the Runner just to find out.
    """
    from .pi_models import PiDispatch
    return PiDispatch.objects.filter(operation=prewarm_op, kind="runner:create",
        request_id="prewarm-create", status="completed", error_code="").exists()


def cleanup_idle_unprompted_prewarm_sessions(*, idle_seconds=PREWARM_IDLE_CLEANUP_SECONDS, limit=8):
    """Task brief item 5: an unprompted prewarm session (never real-prompted
    -- same operation_seq==1/environment:prewarm read as everywhere else
    this concept is checked) idle for idle_seconds disposes the Runner-side
    environment pi_service.create_session's own prewarm admission built,
    if one was ever actually registered there (review fix F2 -- see
    _prewarm_create_actually_registered); a prewarm that failed/was
    skipped before ever reaching the Runner is simply marked done, with no
    dispose attempt and no generation bump at all (nothing real exists to
    dispose, and bumping generation only exists to align the later dispose
    cache key below, which is moot with no dispose to align).

    The dispose key is chosen so a *later* real first prompt's own
    perform() (`previous = PiOperation.objects.filter(session_id=op.
    session_id, generation__lt=op.generation)...; dispose_environment(
    previous, current=op)`) hits this exact same cached PiDispatch row
    instead of re-dispatching a second real `dispose` command against a
    Runner-side session this sweep has already removed --
    dispose_environment's own key is "generation-"+str(current.generation),
    which only ever reads current.generation; a lightweight stand-in
    carrying just that one attribute, set to the *new* (already-bumped)
    session.generation, produces the identical key perform() will later
    compute for its own op (whose generation is this same bumped value,
    since nothing else rotates generation between this sweep and that
    prompt unless scope/selection/role itself changes first, which starts
    an independent rotation of its own and is unaffected by this one).

    updated_at is deliberately left untouched (review fix F1: bumping it
    would reorder this session to the top of every owner-scoped listing
    just from a backend sweep the user never asked about) -- the
    _mark_prewarm_cleanup_done() exclusion above is what stops a cleaned
    session from being reselected, not updated_at.

    Returns the number of sessions this sweep disposed a real environment
    for (never counts a failed/skipped prewarm marked done with no
    dispose -- callers only ever log/observe this as "work actually
    done").
    """
    from django.utils import timezone
    from .pi_models import PiSession, PiOperation, PiFile, PiControl, PiWorkspace, CodexArtifact
    from .policy import mutation
    cutoff = timezone.now() - timedelta(seconds=idle_seconds)
    cleaned = 0
    for session_id in list(_unprompted_prewarm_sessions(cutoff).values_list("id", flat=True)[:limit]):
        with mutation():
            session = PiSession.objects.select_for_update().get(pk=session_id)
            # Re-check every condition fresh under the lock: a real prompt or
            # another sweep pass may have raced ahead since the query above.
            if (session.status != "idle" or session.operation_seq != 1 or session.active_operation_id
                    or session.updated_at >= cutoff):
                continue
            prewarm_op = PiOperation.objects.filter(session=session, seq=1, kind="environment:prewarm").first()
            if not prewarm_op:
                continue
            # Review fix (item 4): a user can stage/upload a file onto a
            # brand-new session (app/ai-pi-agent-view.tsx's own send()
            # uploads stagedFiles right after createSession(), before the
            # message prompt itself lands) or touch the workspace panel,
            # all while operation_seq is still 1 -- none of that bumps
            # operation_seq (only prompt() does). Bumping generation here
            # regardless would make prompt()'s/detail()'s own
            # generation-scoped PiFile/PiControl/PiWorkspace lookups miss
            # exactly what the user just uploaded/touched the moment the
            # real first prompt finally arrives. Skipped entirely (never
            # marked done either -- a session with real activity is, by
            # definition, not "abandoned" the way this sweep is meant to
            # catch, and must still be reconsidered on a later pass once
            # that activity is gone or a real prompt supersedes it)
            # whenever any such row exists for the current generation.
            if (PiFile.objects.filter(session=session, generation=session.generation).exists()
                    or CodexArtifact.objects.filter(session=session, generation=session.generation).exists()
                    or PiControl.objects.filter(session=session, generation=session.generation).exists()
                    or PiWorkspace.objects.filter(session=session, generation=session.generation).exclude(status="uninitialized").exists()):
                continue
            # Review fix F2: a prewarm the Runner never actually registered
            # (failed before/at create, or was itself skipped) has nothing
            # real to dispose -- marked done directly, no generation bump,
            # no dispose attempt, so there is no "generation-N" dispose key
            # for a later real prompt to ever trip over.
            if not _prewarm_create_actually_registered(prewarm_op):
                _mark_prewarm_cleanup_done(prewarm_op, disposed=False)
                continue
            session.epoch += 1
            session.generation += 1
            session.save(update_fields=["epoch", "generation"])
            new_generation = session.generation
        try:
            dispose_environment(prewarm_op, current=SimpleNamespace(generation=new_generation))
            _mark_prewarm_cleanup_done(prewarm_op, disposed=True)
            cleaned += 1
        except Exception:
            # Review fix round 4 (F1 residual): a dispose that itself
            # raised (Runner restarted mid-dispose, a transport timeout,
            # etc.) used to leave this session un-marked here -- but
            # session.generation was *already* bumped and saved above,
            # before this dispose was even attempted. Every later sweep
            # pass still matched this exact session (the dedicated marker
            # was never written, and the old code had no generation-based
            # exclusion either), bumped generation a second time, and sent
            # a second real dispose -- unboundedly, each pass creating one
            # more control:rotate dispatch row. Marked done here too now
            # (disposed="unknown", distinct from the True/False outcomes
            # above -- the real dispose result genuinely never resolved,
            # not "known to need no dispose" like the False case), so
            # _unprompted_prewarm_sessions() never reselects this session
            # again regardless of this exact failure mode. The real,
            # possibly-unresolved dispose outcome itself stays fully
            # recorded on dispose_environment's own control:rotate
            # dispatch row (its own except block already marked that
            # "unknown") -- this marker is bookkeeping for the sweep's own
            # selection query only, never a claim that the Runner-side
            # environment is actually gone.
            #
            # The later freeze risk this used to also create (perform()'s
            # own dispose_environment(previous, current=op) call finding
            # that same cached "unknown" control:rotate row and raising
            # pi_cleanup_unknown for the user's real first prompt) is
            # handled separately, in perform() itself -- see
            # _resolve_stuck_prewarm_cleanup_dispose's own docstring.
            _mark_prewarm_cleanup_done(prewarm_op, disposed="unknown")
            logging.getLogger(__name__).exception(
                "pi_worker prewarm idle cleanup dispose failed for session %s", session_id)
    return cleaned


def prewarm_cleanup_settings():
    interval = int(os.getenv("PI_PREWARM_CLEANUP_SWEEP_SECONDS", "60"))
    idle_seconds = int(os.getenv("PI_PREWARM_CLEANUP_IDLE_SECONDS", str(PREWARM_IDLE_CLEANUP_SECONDS)))
    limit = int(os.getenv("PI_PREWARM_CLEANUP_BATCH_LIMIT", "8"))
    if not 10 <= interval <= 3600:
        raise SystemExit("PI_PREWARM_CLEANUP_SWEEP_SECONDS out of bounds")
    if not 60 <= idle_seconds <= 24 * 3600:
        raise SystemExit("PI_PREWARM_CLEANUP_IDLE_SECONDS out of bounds")
    if not 1 <= limit <= 64:
        raise SystemExit("PI_PREWARM_CLEANUP_BATCH_LIMIT out of bounds")
    return interval, idle_seconds, limit


def prewarm_cleanup_loop(stopped, interval, idle_seconds, limit):
    from django.db import connections
    try:
        return _prewarm_cleanup_loop(stopped, interval, idle_seconds, limit)
    finally:
        connections.close_all()


def _prewarm_cleanup_loop(stopped, interval, idle_seconds, limit):
    from django.db import close_old_connections
    while not stopped.wait(interval):
        close_old_connections()
        if not ensure_loop_connection(stopped):
            break
        try:
            cleaned = cleanup_idle_unprompted_prewarm_sessions(idle_seconds=idle_seconds, limit=limit)
            if cleaned:
                logging.getLogger(__name__).info("pi prewarm cleanup disposed %d idle unprompted session(s)", cleaned)
        except Exception:
            # One bad sweep must never stop future sweeps or the queue worker.
            logging.getLogger(__name__).exception("pi prewarm idle cleanup sweep failed")


def gateway_url() -> str:
    """Match the runner's exact callback before taking any queue work."""
    from pandas_runner.native_isolation import native_port
    expected = f"http://127.0.0.1:{native_port(8112)}/api/ai/pi/gateway"
    if os.getenv("PI_GATEWAY_URL", expected) != expected:
        from .policy import AiError
        raise AiError("Pi 网关必须使用独立精确回环路径", "service_unavailable", 503)
    return expected


def gateway_capability(op):
    from django.utils import timezone
    from .pi_models import PiOperation
    from .policy import mutation
    url = gateway_url()
    token = secrets.token_urlsafe(48)
    seconds = 300  # Renewable operation-bound capability; not a run timeout.
    with mutation():
        PiOperation.objects.filter(pk=op.pk, lease_token=op.lease_token, status="running").update(
            capability_hash=hashlib.sha256(token.encode()).hexdigest(), capability_expires_at=timezone.now()+timedelta(seconds=seconds))
    return {"url": url, "capability": token}


# Contract 4.7: per-toolName extra fields ingest() mirrors into the public
# tool_start/tool_end event, on top of the existing `name` (=toolName) key.
# Pure function of the flat runner-event record (`data`, the same dict
# ingest()'s own `kind`/`data` unpacking already produces) -- never touches
# the DB or any lock itself; ingest() still runs every new field through
# policy.passive(..., 64 KiB) before it is ever written, same as the
# existing workspace_ui branch already does for its own effect dict.
_COMMAND_FIELD_LIMIT = 4000
_OUTPUT_FIELD_TAIL_LIMIT = 8000


# Redact before taking a preview so a clipped token cannot be exposed.
_SENSITIVE_KEY = re.compile(r"(?i)(?:api[-_]?key|token|authorization|cookie|password|passwd|secret|credential|private[-_]?key)")
_SENSITIVE_TEXT = re.compile(
    r"""(?ix)(?:\b(?:authorization|cookie)\s*:\s*[^\r\n]+|\b(?:bearer|basic)\s+[^\s,;]+|\bsk-[a-z0-9_-]{12,}|"""
    r"""(?<![\w.-])[\w.-]{0,100}(?:api[-_]?key|token|authorization|cookie|password|passwd|secret|credential|private[-_]?key)"""
    r"""[\w.-]{0,100}["']?\s*(?:[:=]\s*|\s+)(?:"[^"]*"|'[^']*'|[^\s,;]+))"""
)


def _public_tool_value(value, depth=0):
    if depth > 16:
        return "[省略]"
    if isinstance(value, dict):
        return {key: "[已隐藏]" if _SENSITIVE_KEY.search(str(key)) else _public_tool_value(item, depth + 1)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_public_tool_value(item, depth + 1) for item in value]
    if isinstance(value, str):
        return _SENSITIVE_TEXT.sub("[已隐藏]", value)
    return value


def _codex_tool_event_extra(data):
    tool_name = data.get("toolName")
    if tool_name == "exec_command":
        command = _public_tool_value(data.get("command"))
        output = _public_tool_value(data.get("output")) if isinstance(data.get("output"), str) else ""
        truncated = len(output) > _OUTPUT_FIELD_TAIL_LIMIT
        return {
            "command": (command if isinstance(command, str) else "")[:_COMMAND_FIELD_LIMIT],
            "exitCode": data.get("exitCode") if isinstance(data.get("exitCode"), int) else None,
            "output": output[-_OUTPUT_FIELD_TAIL_LIMIT:],
            # Second-review fix (contract 4.7 / 2): mirrors the same
            # truncated/originalLength shape the system_tool arguments/
            # result summary below now always attaches on overflow, so a
            # reader cannot mistake a tail-clipped command output for the
            # complete one.
            **({"truncated": True, "originalLength": len(output)} if truncated else {}),
            "status": data.get("status"),
        }
    if tool_name == "file_change":
        changes = data.get("changes")
        safe_changes = []
        if isinstance(changes, list):
            for change in changes[:50]:
                if isinstance(change, dict):
                    safe_changes.append({"path": str(change.get("path", ""))[:512], "kind": change.get("kind")})
        return {"changes": safe_changes}
    if tool_name == "system_tool":
        arguments, result = data.get("arguments"), data.get("result")
        return {
            "tool": str(data.get("name", "") or "")[:160],
            "server": str(data.get("server", "") or "")[:160],
            "arguments": _system_tool_field_summary(arguments),
            "result": _system_tool_field_summary(result),
            # Contract 4.7: "error（≤2000，只记文本）" -- unlike arguments/
            # result (kept as JSON), a tool-call error is recorded as text
            # only, never the original structured error object.
            "error": _public_tool_value(str(data.get("error", "")))[:2000] if data.get("error") is not None else None,
            "status": data.get("status"),
        }
    return {}


# Second-review fix (contract 4.7 / 6): this used to run `policy.passive`
# directly on the raw arguments/result JSON with an 8 KiB cap, which
# *raises* past that cap -- an MCP tool result over 8 KiB (ordinary; the
# contract's own review notes a real one can run to 40000 characters) made
# this whole ingest() call fail, so the entire runner event batch (not just
# this one tool_execution_end) was lost. ingest() has no per-event retry of
# its own: a raised AiError here propagates out of ingest()'s surrounding
# `with mutation():` block and the worker simply never advances past this
# event. Second review finding (contract 6): even well under 8 KiB, storing
# the full tool arguments/result on every system_tool event grows this
# table faster than Pi's own (which only ever stores `name`) -- so this
# keeps only a short, bounded preview rather than a near-8-KiB blob, with
# the same truncation shape applied whether the cause is the 2000-character
# preview cap or genuine size.
_SYSTEM_TOOL_FIELD_PREVIEW_LIMIT = 2000


def _system_tool_field_summary(value):
    if value is None:
        return None
    from .policy import canonical as _canonical_system_tool_field
    try:
        value = _public_tool_value(value)
        encoded = _canonical_system_tool_field(value)
    except (ValueError, TypeError):
        # Not JSON-encodable at all (e.g. NaN) -- never let a malformed
        # runner-reported value raise and lose the whole event batch.
        encoded = str(value)
    if len(encoded) <= _SYSTEM_TOOL_FIELD_PREVIEW_LIMIT:
        return value
    return {"truncated": True, "originalLength": len(encoded), "preview": encoded[:_SYSTEM_TOOL_FIELD_PREVIEW_LIMIT]}


def ingest(op, result):
    from django.utils import timezone
    from .pi_models import PiOperation, PiSession
    from . import pi_service as service
    from .policy import AiError, canonical, mutation
    values = result.get("events", [])
    if not isinstance(values, list) or len(values)>1000:
        raise AiError("PiRunner 事件响应无效", "pi_runner_unknown", 503)
    settled = False
    with mutation():
        current = PiOperation.objects.select_for_update().get(pk=op.pk)
        service.principal_for(current)
        if current.lease_token != op.lease_token:
            raise AiError("Pi worker 租约失效", "pi_runner_unknown", 409)
        session = PiSession.objects.select_for_update().get(pk=op.session_id)
        from .pi_codex import engine_for
        # Pi's own central tool is also named system_tool; only Codex
        # sessions store tool arguments/results, Pi keeps {"name"} only.
        codex_session = engine_for(session) == "codex"
        for value in values:
            if not isinstance(value, dict) or type(value.get("eventSeq")) is not int:
                raise AiError("PiRunner 事件标识无效", "pi_runner_unknown", 503)
            seq = value["eventSeq"]
            if seq <= session.runner_event_seq:
                continue
            if seq != session.runner_event_seq+1:
                raise AiError("PiRunner 事件序号存在缺口", "pi_runner_unknown", 503)
            session.runner_event_seq = seq
            if value.get("operationId") != op.id or value.get("seq") != op.seq:
                # A late previous-run event cannot be attached to this run.
                continue
            kind = value.get("type", value.get("event", {}).get("type"))
            data = value.get("data", value.get("event", value))
            if not isinstance(data, dict):
                data = {}
            tool_id = data.get("toolCallId")
            tool_ref = {"toolCallId": tool_id} if codex_session and isinstance(tool_id, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", tool_id) else {}
            if kind == "agent_settled":
                settled = True
                service.event(session, "agent_settled", {"status": data.get("status", "settled")}, current)
            elif kind == "assistant_message":
                from .pi_public_text import record_runner_answer
                txt = data.get("text", "")
                if isinstance(txt, str):
                    record_runner_answer(session, current, txt,
                                         runner_phase=data.get("phase") if codex_session else None)
            elif kind in {"text_delta", "user_message"}:
                txt = data.get("text", data.get("delta", ""))
                if isinstance(txt, str):
                    service.event(session, kind, {"text": txt}, current)
            elif kind == "message_update":
                update = data.get("assistantMessageEvent", {})
                if isinstance(update, dict) and update.get("type") == "text_delta" and isinstance(update.get("delta"), str):
                    service.event(session, "text_delta", {"text": update["delta"]}, current)
            elif kind == "message_end":
                message = data.get("message", {})
                if isinstance(message, dict) and message.get("role") == "assistant":
                    content = message.get("content", [])
                    txt = "\n".join(block["text"] for block in content if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)) if isinstance(content, list) else ""
                    if txt:
                        from .pi_public_text import record_runner_answer
                        record_runner_answer(session, current, txt)
            elif kind in {"tool_execution_start", "tool_execution_end"}:
                from .policy import passive as _passive_tool_event
                event_data = {"name": str(data.get("toolName", ""))[:160], **tool_ref,
                              **(_codex_tool_event_extra(data) if codex_session else {})}
                _passive_tool_event(event_data, 64 * 1024)
                service.event(session, "tool_start" if kind.endswith("start") else "tool_end", event_data, current)
            elif kind == "workspace_ui":
                from .pi_workspace import public
                from .policy import passive
                effect = public(data)
                passive(effect, 64 * 1024)
                service.event(session, "workspace_ui", effect, current)
            elif kind == "error":
                err_code = "pi_agent_error"
                if codex_session:
                    from .pi_models import PiDispatch
                    for resp_raw in PiDispatch.objects.filter(
                        operation=current, kind__in=["codex_model", "codex_mcp"], status="completed"
                    ).order_by("-created_at").values_list("response_json", flat=True)[:5]:
                        try:
                            resp_obj = json.loads(resp_raw or "{}")
                        except (ValueError, TypeError):
                            resp_obj = {}
                        cand = (resp_obj.get("json") or {}).get("error") if isinstance(resp_obj, dict) and isinstance(resp_obj.get("json"), dict) else None
                        if isinstance(cand, str) and re.fullmatch(r"[a-z][a-z0-9_]{1,80}", cand):
                            err_code = cand
                            break
                    else:
                        if data.get("code") == "codex_turn_failed":
                            err_code = "codex_turn_failed"
                    if not current.error_code and err_code != "pi_agent_error":
                        current.error_code = err_code
                service.event(session, "error", {"code": err_code}, current)
            elif kind == "codex_notice" and codex_session:
                # Batch 1 item 2 (contract section 8): a config/deprecation/
                # model-rerouted or transient top-level notice from Codex
                # 0.172.0 -- never a turn failure (map_event/CodexSession
                # already keep this out of self.error/self.phase). Recorded
                # as its own event type so the frontend can label it
                # "提示" instead of "执行异常"; gated on codex_session even
                # though the Runner only ever emits this kind for a
                # CodexSession, matching this function's existing
                # codex_session gate on every other Codex-only event shape.
                message = data.get("message")
                _NOTICE_MESSAGE_LIMIT = 500
                service.event(session, "notice", {
                    "message": (message if isinstance(message, str) else "")[:_NOTICE_MESSAGE_LIMIT]}, current)
            elif kind == "codex_reasoning_summary" and codex_session:
                # Batch 1 item 3 (contract section 8): the model's own
                # reasoning *summary* text for this turn -- never the raw/
                # original reasoning, never encrypted_content. Recorded as
                # its own event type ("reasoning_summary", avoiding the
                # thinking*/reasoning_content names server.py's own
                # public_value filter drops) so the frontend can label it
                # "思考摘要" and render it with AiMarkdown.
                message = data.get("message")
                _REASONING_SUMMARY_LIMIT = 4000
                service.event(session, "reasoning_summary", {
                    "message": (message if isinstance(message, str) else "")[:_REASONING_SUMMARY_LIMIT]}, current)
            elif kind == "codex_usage":
                # Contract 4.7: "只作展示" -- no billing happens here (that
                # already happened in pi_codex.model_relay, contract 4.2
                # step 6, against the real Responses usage object);
                # codex_usage is Codex's own per-turn self-report, recorded
                # purely for the page to show, never summed into cost.
                usage = data.get("usage")
                if isinstance(usage, dict):
                    service.event(session, "usage", {
                        "inputTokens": usage.get("input_tokens"), "cachedInputTokens": usage.get("cached_input_tokens"),
                        "outputTokens": usage.get("output_tokens"), "reasoningTokens": usage.get("reasoning_tokens")},
                        current)
            elif kind == "codex_subagent" and codex_session:
                # Batch 2 item 5 (task brief): one event per collab_tool_call
                # item.started/item.completed (backend/pi_runner/codex.py's
                # map_event already strips this down to tool/status/
                # receiverCount/prompt preview -- never the collaborator's
                # own agents_states/message text). Recorded as its own event
                # type so the frontend can render "子代理：派出/发消息/
                # 等待/关闭 + 状态" instead of a generic tool_start/tool_end
                # row; gated on codex_session for the same reason every
                # other Codex-only event shape here is.
                tool = data.get("tool")
                status = data.get("status")
                prompt = data.get("prompt")
                # Defense in depth, same as codex_notice's own re-truncation
                # just above: map_event (backend/pi_runner/codex.py) already
                # truncates to 500, but Django never trusts the runner's own
                # string handling as the only bound.
                service.event(session, "subagent", {**tool_ref,
                    "tool": tool if isinstance(tool, str) else None,
                    "status": status if isinstance(status, str) else None,
                    "receiverCount": data.get("receiverCount") if isinstance(data.get("receiverCount"), int) else 0,
                    "prompt": _public_tool_value(prompt)[:500] if isinstance(prompt, str) else None}, current)
            elif kind == "codex_zombie_alert":
                # Contract 4.7: "只存档，不做别的处理" -- recorded as
                # evidence only; it never changes operation/session status
                # or triggers any other side effect here (map_event/
                # CodexSession already decided this is non-fatal, contract
                # 2.6's second-review item 3).
                service.event(session, "codex_zombie_alert", {
                    "code": data.get("code"), "count": data.get("count")}, current)
            # codex_thread and codex_unmapped are dropped at the Runner
            # itself (CodexSession._apply_codex_event, contract 4.7: "丢弃，
            # 不落 PiEvent") and never reach this function's `kind` at all;
            # reasoning items never even become a runner event (map_event's
            # own "never falls to disk" branch) -- there is no `kind` value
            # for either that this function would need to ignore here.
        session.save(update_fields=["runner_event_seq"])
        if result.get("workspace") or isinstance(result.get("state"), dict) and any(k in result["state"] for k in ("pendingUi", "controls", "terminals", "activities", "hasUnresolvedActivities")):
            from . import pi_workspace
            pi_workspace.ingest(session, pi_workspace._workspace(session), current, result)
        current.lease_expires_at, current.updated_at = timezone.now()+timedelta(seconds=120), timezone.now()
        current.save(update_fields=["lease_expires_at", "updated_at", "error_code"])
    return settled


def complete(op, result):
    import tempfile
    from . import codex_artifacts
    from .pi_models import PiExport
    from . import pi_service as service
    from .policy import AiError
    status = result.get("status")
    if status not in {"settled", "handled", "failed", "aborted"} or result.get("hasMore") is True:
        return False
    receipt = result.get("terminalReceipt")
    if (result.get("filesCollected") is not True or not isinstance(receipt, dict) or receipt.get("operationId") != op.id
            or receipt.get("status") != status or type(receipt.get("eventSeq")) is not int):
        return False
    files = result.get("files", [])
    if not isinstance(files, list) or len(files)>30 or not all(isinstance(item, dict) for item in files):
        raise AiError("PiRunner 文件响应无效", "pi_runner_unknown", 503)
    if receipt.get("files") != [item.get("sha256") for item in files if isinstance(item, dict)]:
        raise AiError("PiRunner 终态与文件清单不匹配", "pi_runner_unknown", 503)
    payload = json.loads(op.payload_json)
    if payload.get("engine") == "codex" and payload.get("artifactProtocol") == 2:
        if PiExport.objects.filter(operation=op, status__in=["queued", "running"]).exists():
            return False
        with tempfile.TemporaryFile() as staging:
            rows, rejected = [], False
            if status != "aborted":
                try:
                    rows = codex_artifacts.stage_outputs(op, files, staging)
                except service.PiWorkCanceled:
                    # The locked state below is authoritative.
                    rejected = True
                except AiError as error:
                    if error.code != "payload_too_large":
                        raise
                    rejected = True
            return _commit_complete(op, receipt, status, files, staging, rows, rejected)
    return _commit_complete(op, receipt, status, files)


def _commit_complete(op, receipt, status, files, staging=None, rows=None, rejected=False):
    from django.utils import timezone
    from .pi_models import PiOperation, PiSession, PiExport
    from . import pi_service as service, codex_artifacts
    from .policy import AiError, mutation
    with mutation():
        current = PiOperation.objects.select_for_update().get(pk=op.pk)
        service.principal_for(current)
        session = PiSession.objects.select_for_update().get(pk=op.session_id)
        if receipt["eventSeq"] > session.runner_event_seq:
            return False
        canceled = current.cancel_requested or status == "aborted"
        if canceled:
            service.stop_exports(current)
        if PiExport.objects.filter(operation=current, status__in=["queued", "running"]).exists():
            return False
        # Cancellation preserves previously published files and the workspace,
        # but the late terminal snapshot must not publish new output files.
        if staging is not None and not canceled:
            if not rejected:
                try:
                    codex_artifacts.publish_outputs(rows, session, staging)
                except AiError as error:
                    if error.code != "payload_too_large":
                        raise
                    rejected = True
            if rejected:
                status = "failed"
                current.error_code = "payload_too_large"
                service.event(session, "error", {"code": current.error_code}, current)
        for index, item in enumerate([] if canceled or staging is not None else files):
            if not isinstance(item, dict) or not isinstance(item.get("base64"), str) or len(item["base64"])>12*1024*1024:
                raise AiError("PiRunner 文件内容无效", "pi_runner_unknown", 503)
            raw = base64.b64decode(item["base64"], validate=True)
            if hashlib.sha256(raw).hexdigest() != item.get("sha256"):
                raise AiError("PiRunner 文件哈希不匹配", "pi_runner_unknown", 503)
            service.save_file(session, current, f"{op.id}-{index}", item.get("fileName"), item.get("mimeType"), raw, direction="output")
        current.status = "canceled" if canceled else "failed" if status == "failed" else "succeeded"
        current.capability_hash, current.lease_token, current.lease_expires_at = "", "", None
        current.updated_at = timezone.now()
        current.save()
        session.status, session.active_operation_id = "idle", ""
        session.save()
        service.event(session, "status", {"status": current.status}, current)
        from .pi_models import PiUiRequest, PiControl
        PiUiRequest.objects.filter(operation=current, status="pending").update(status="expired")
        if current.kind == "workspace:compact":
            control = PiControl.objects.filter(id=json.loads(current.payload_json).get("controlId"), operation=current).first()
            if control and control.status not in {"unknown", "failed", "completed", "handled"}:
                control.status = "failed" if current.status in {"failed", "canceled"} else "completed"
                control.result_json = json.dumps({"operationId": current.id, "status": current.status})
                control.error_code = "pi_operation_canceled" if current.status == "canceled" else current.error_code
                control.save(update_fields=["status", "result_json", "error_code"])
    return True


def _settle_codex_follow_up(op, *, succeeded):
    """Batch 2 item 6 (user decision, queued follow-up A): called only from
    perform() right after complete(op, result) has returned True for a
    `prompt` operation on an engine=="codex" session (op is already
    terminal; the session is already back to idle/no-active-operation,
    unless `op` was itself canceled while still `queued` -- see abort()'s
    own synchronous discard call for that one case, which never reaches
    here at all since it never calls complete()).

    `succeeded`: True only when op.status (re-read fresh below, not the
    possibly-stale in-memory `op` the caller holds) is "succeeded" -- the
    one outcome the user decided should auto-continue a queued message.
    Every other terminal status (failed, canceled) discards the queued
    entry instead, with a notice explaining why, same as every other
    non-succeeded path (abort's synchronous queued-cancel, fail_before_
    prompt, the pi_canceled_before_prompt except branch, freeze()) already
    does -- this is just the one of those paths that also knows how to
    auto-continue on the one outcome that qualifies.

    Builds the principal the same way runner_dispatch's own
    terminal_control branch above already does for an unlocked session
    (Principal(owner_email, owner_email, actor_role, scope) through
    current_principal(write=True, background=True)) -- principal_for(op)
    cannot be reused here: it requires operation.status in {"running",
    "canceling"} and session.active_operation_id == operation.id, both of
    which are already false by the time this runs (that is the whole point
    of waiting for complete() to flip the session back to idle first).

    A dropped follow-up (stale generation, frozen session, revoked
    permission, or any other failure) is recorded as a visible "notice"
    event via pi_service.discard_codex_follow_up -- the same event type
    and shape batch 1's codex_notice handling above already uses -- and
    never raised: this runs after the triggering operation's own worker
    pass has already fully succeeded, so nothing here can or should fail
    that pass.
    """
    from .pi_models import PiSession
    from . import pi_service as service
    from .policy import AiError, mutation, current_principal
    from sales.auth import Principal
    try:
        session = PiSession.objects.get(pk=op.session_id)
    except PiSession.DoesNotExist:
        return
    except Exception:
        # Broad on purpose, same reasoning as the except Exception further
        # down: a lookup failure here (e.g. a transient DB error) must
        # never propagate into perform()'s own outer except, which would
        # freeze the already-succeeded triggering operation.
        logging.getLogger(__name__).exception(
            "pi_worker codex follow-up session lookup failed for operation %s", op.id)
        return
    if not succeeded:
        try:
            service.discard_codex_follow_up(op, "本轮未成功完成")
        except Exception:
            logging.getLogger(__name__).exception(
                "pi_worker codex follow-up discard failed for operation %s", op.id)
        return
    try:
        if not service._follow_up_row(op.id):
            return
        # Background authorization may call the gateway. Do it before taking
        # the write lock, then revalidate the parent and scope inside prompt.
        principal = current_principal(
            Principal(session.owner_email, session.owner_email, session.actor_role, json.loads(session.scope_json)),
            write=True, background=True)
        with mutation(principal):
            queued = service.take_codex_follow_up(op)
            if queued:
                payload = {**queued["payload"], "clientRequestId": queued["clientRequestId"]}
                service.prompt(session.id, payload, principal, resume_after=op)
        return
    except AiError as error:
        reason = str(error)
    except Exception:
        logging.getLogger(__name__).exception(
            "pi_worker codex follow-up resume failed for session %s; dropping queued message", session.id)
        reason = "续接排队消息时发生未知错误"
    # An unsuccessful prompt rolls the pop back as well. Discard with the
    # original request ID so pending clients can reconcile without resending.
    service.discard_codex_follow_up(op, reason)


def heartbeat(op, stopped):
    from django.db import connections
    try:
        return _heartbeat_loop(op, stopped)
    finally:
        connections.close_all()


def _heartbeat_loop(op, stopped):
    from django.db import close_old_connections
    from django.utils import timezone
    from .pi_models import PiOperation
    from . import pi_service as service
    from .policy import AiError, current_principal, mutation
    from sales.auth import Principal
    while not stopped.wait(10):
        close_old_connections()
        try:
            with mutation():
                current = PiOperation.objects.select_for_update().get(pk=op.pk)
                from .pi_models import PiSession
                session = PiSession.objects.select_for_update().get(pk=op.session_id)
                if (current.lease_token != op.lease_token or current.status not in {"running", "canceling"}
                        or (session.active_operation_id, session.epoch, session.generation) != (op.id, op.epoch, op.generation)):
                    return
                try:
                    current_principal(Principal(session.owner_email, session.owner_email, current.actor_role, json.loads(current.scope_json)), write=True)
                except AiError:
                    service._freeze(session)
                    return
                current.lease_expires_at = timezone.now()+timedelta(seconds=120)
                current.capability_expires_at = timezone.now()+timedelta(seconds=300)
                current.save(update_fields=["lease_expires_at", "capability_expires_at"])
        except Exception:
            return


class CodexBridgeConcurrency:
    """User decision (batch 2 item 2): one of these is created per perform()
    call (never shared across operations/threads) and passed into every
    bridge() call for that operation's whole run, so in-flight tracking
    survives across the outer while loop's repeated polling of the same
    Runner state -- a requestId pi_gateway.execute() is still running for
    in a background thread must never be submitted a second time just
    because the Runner's own pendingGatewayRequests snapshot still lists
    it (it stays listed there until this operation's own gateway_response
    dispatch for it is recorded, which only happens once the thread
    actually finishes).

    Bounded at CODEX_MAX_CONCURRENT_MODEL_DISPATCHES (pi_gateway.py; kept
    in sync with the container's own agents.max_concurrent_threads_per_
    session=4 config -- main thread + up to 4 collaborators = 5): the pool
    itself is the only thing enforcing that ceiling on this process's own
    side (Django's pi_gateway.execute() admission fence is a second,
    independent ceiling at the database layer, already in place before
    this item -- see pi_gateway.py's own CODEX_MAX_CONCURRENT_MODEL_
    DISPATCHES comment). engine=="pi" sessions never construct one of
    these at all (perform() only creates it for engine=="codex");
    Pi's own single in-flight `model` dispatch stays fully serial through
    the exact same inline execute()-then-runner_dispatch() call bridge()
    always used before this item.
    """
    def __init__(self, max_workers):
        from concurrent.futures import ThreadPoolExecutor
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="pi-codex-model")
        self._lock = threading.Lock()
        self._inflight = set()  # requestId strings currently submitted and not yet finished.
        self._first_error = None  # (exception, traceback) tuple from the first worker thread to raise.

    def try_claim(self, request_id):
        """True (and marks in-flight) exactly once per requestId until
        release() is called for it -- a second bridge() call on the same
        still-pending requestId (the normal case while the first call's
        own thread is still running) returns False and submits nothing."""
        with self._lock:
            if request_id in self._inflight:
                return False
            self._inflight.add(request_id)
            return True

    def release(self, request_id):
        with self._lock:
            self._inflight.discard(request_id)

    def submit(self, fn, *args):
        # Suggestion item (2026-12-07 review): ThreadPoolExecutor.submit does
        # not propagate the calling thread's contextvars to the worker
        # thread by itself (each OS thread starts with a fresh, empty
        # Context) -- without this, transport._cancel_check (set for this
        # operation's whole lifetime by pi_worker.main's execute_operation,
        # on the thread perform() itself runs on) reads back as unset
        # inside _codex_model_worker -> pi_gateway.execute()'s own
        # `parent_cancel = transport._cancel_check.get()`, so a Codex
        # model call dispatched onto this pool silently lost the "Pi
        # worker is stopping" cancellation signal every other model call
        # (Pi's own inline bridge(), and Codex's own non-pooled kinds)
        # still gets. copy_context() snapshots the submitting thread's
        # current Context (contextvars.Context is a plain, immutable-ish
        # mapping safe to read from multiple threads; .run() on it does
        # not mutate the original) at the moment of this submit() call, so
        # each worker thread sees the same _cancel_check/_cancel_watcher_scope/
        # _deadline/_provider_send_fence values the submitting thread had
        # right then -- never a live, mutating link back to it.
        import contextvars
        context = contextvars.copy_context()
        self._executor.submit(context.run, self._run, fn, *args)

    def _run(self, fn, *args):
        from django.db import close_old_connections, connections
        # Django connections are thread-local (ConnectionHandler storage);
        # a brand-new worker thread starts with none at all, the same as
        # any other freshly spawned thread in this process (e.g. the
        # cancellation watcher threads transport.py's own
        # _SocketCancellationWatch already starts per model call).
        # close_old_connections() is a no-op the first time (nothing to
        # close yet) and is what the rest of this codebase already calls
        # at the top of every other long-running loop iteration (see
        # claim()'s own loop, _export_loop, etc.) -- called here for
        # symmetry/defense-in-depth, not because anything is known to be
        # stale on a fresh thread.
        close_old_connections()
        try:
            fn(*args)
        except BaseException as error:  # noqa: BLE001 -- must capture every exception, not just AiError/Exception, to report it on the main thread exactly as the old synchronous call site would have let it propagate.
            with self._lock:
                if self._first_error is None:
                    self._first_error = error
        finally:
            # Each worker thread owns exactly one connection for its own
            # lifetime (opened implicitly by whatever ORM call fn() makes,
            # closed here) -- never shared with another thread, and never
            # left open once this thread's one piece of work is done
            # (ThreadPoolExecutor reuses OS threads across submit() calls,
            # so a connection left open here would otherwise leak for the
            # life of the pool, not just one request).
            connections.close_all()

    def raise_first_error(self):
        """Called from the main perform() thread on every polling pass (the
        same cadence it already checks current.cancel_requested at) so an
        exception a worker thread captured is re-raised on the main thread
        promptly, reaching perform()'s own outer except Exception handler
        (and therefore freeze()) exactly the way a synchronous execute()
        call raising the same exception always did -- never silently
        swallowed, never left for only the next natural call into bridge()
        to notice."""
        error = self.raise_first_error_or_none()
        if error is not None:
            raise error

    def raise_first_error_or_none(self):
        """Same pop as raise_first_error (never re-raised on a second call
        for the same captured error), but returns it instead of raising --
        for perform()'s own finally block (suggestion item, 2026-12-07
        review), called after this same pool's shutdown() has already
        joined every worker thread, once the operation has already reached
        its own terminal outcome and raising here could no longer change
        it. Named *_or_none, not a bare pop, so a caller that does want the
        raise (raise_first_error above) stays the obviously-named default."""
        with self._lock:
            error, self._first_error = self._first_error, None
        return error

    def shutdown(self):
        # wait=True: perform()'s own finally block (dispose_environment,
        # heartbeat_stopped.set()) must never run concurrently with a
        # worker thread still mid-dispatch against the same operation's
        # rows -- this blocks only as long as any already-submitted work
        # takes to finish its own runner_dispatch()/dispatch-row update,
        # the same work a fully serial bridge() call would already have
        # blocked perform() on inline. cancel_futures is not used: an
        # in-flight PiDispatch row with status="sent" must still resolve
        # normally (to "completed" or "unknown"), never be abandoned mid-
        # write, to match the existing "no unknown POST is replayed"
        # discipline every other dispatch kind here already follows.
        self._executor.shutdown(wait=True)


def _codex_model_worker(op, payload, concurrency):
    """One pi_gateway.execute() call plus its own runner_dispatch(), run on
    a dedicated worker thread for exactly one codex_model requestId. Mirrors
    the old inline try/except PiWorkCanceled: return (not propagate) means
    "no gateway_response to send for the Runner's own next poll to clear" --
    PiWorkCanceled is pi_gateway.execute()'s own signal that the dispatch
    row was already resolved as canceled; any other exception is left to
    propagate out of this function so CodexBridgeConcurrency._run's own
    except BaseException captures it as this run's first_error.
    """
    from . import pi_gateway, pi_service as service
    from .policy import AiError
    request_id = payload["requestId"]
    try:
        try:
            response = pi_gateway.execute(payload, secrets.token_hex(16))
        except service.PiWorkCanceled:
            return
        except AiError as error:
            if error.code != "ai_chat_quota_exceeded":
                raise
            response = {"status": 429, "contentType": "application/json", "json": {"error": error.code}}
        runner_dispatch(op, "gateway_response", {"requestId": request_id, "response": response}, request_id=request_id)
    finally:
        concurrency.release(request_id)


def bridge(op, result, *, engine="pi", concurrency=None):
    """Only HMAC-authenticated runner state can supply bridge requests.

    `concurrency` (a CodexBridgeConcurrency, batch 2 item 2 user decision)
    is only ever non-None for engine=="codex" (perform() creates one only
    on that branch) -- a Pi session's own single `model`-kind request is
    always executed inline, synchronously, exactly as before this item;
    the admission fence pi_gateway.execute() itself enforces already
    guarantees a Pi operation never has more than one live dispatch of
    either kind at once (pi_gateway.py's own existing contract 4.1 rule),
    so there was never a concurrency opportunity to take for it in the
    first place.
    """
    from . import pi_gateway, pi_service as service
    from .policy import AiError
    pending = result.get("state", {}).get("pendingGatewayRequests", result.get("pendingGatewayRequests", []))
    if not isinstance(pending, list) or len(pending)>32:
        raise AiError("Pi 网关桥请求无效", "pi_runner_unknown", 503)
    for payload in pending:
        if not isinstance(payload, dict) or any(payload.get(key) != value for key, value in identity(op).items()):
            raise AiError("Pi 网关桥请求身份无效", "pi_runner_unknown", 503)
        if concurrency is not None and engine == "codex" and payload.get("kind") == "codex_model":
            request_id = payload.get("requestId")
            if not isinstance(request_id, str):
                raise AiError("Pi 网关桥请求身份无效", "pi_runner_unknown", 503)
            if not concurrency.try_claim(request_id):
                # Still running from an earlier bridge() call on this same
                # operation -- the Runner's own pendingGatewayRequests
                # snapshot keeps listing it until this exact requestId's
                # gateway_response dispatch is recorded, which only
                # happens once the worker thread actually finishes.
                # Admitting it a second time here would mean two threads
                # racing pi_gateway.execute() for the identical requestId
                # at once, which that function's own PiDispatch(operation,
                # kind, request_id) uniqueness (contract 4.1) would then
                # have to reject one side of as a 409 -- skipped here
                # instead, before ever reaching that layer.
                continue
            concurrency.submit(_codex_model_worker, op, payload, concurrency)
            continue
        # Pi's own `model` kind, or any non-model kind on a Codex session
        # (tool/file/admission/codex_mcp) -- the task brief only asks for
        # concurrency on Codex's own model dispatches specifically; every
        # other kind keeps the exact inline synchronous call bridge() has
        # always used, including on an engine=="codex" session (Codex's
        # own MCP tool calls are already bounded to Codex's own container-
        # side single-tool-call-at-a-time contract, unrelated to this
        # item's own concurrency cap).
        try:
            response = pi_gateway.execute(payload, secrets.token_hex(16))
        except service.PiWorkCanceled:
            return  # The next loop sends abort; it clears Runner's pending work.
        except AiError as error:
            if error.code != "ai_chat_quota_exceeded":
                raise
            response = (
                {"status": 429, "contentType": "application/json", "json": {"error": error.code}}
                if payload.get("kind") == "codex_model"
                else {"error": error.code}
            )
        runner_dispatch(op, "gateway_response", {"requestId": payload["requestId"], "response": response}, request_id=payload["requestId"])


def dispose_environment(operation, *, current=None):
    from django.utils import timezone
    from .pi_models import PiDispatch
    from . import pi_transport
    from .policy import AiError, canonical, digest, mutation, uid
    key = "generation-"+str(current.generation) if current else "dispose"
    kind = "control:rotate" if current else "control:freeze"
    with mutation():
        record, _ = PiDispatch.objects.get_or_create(operation=operation, kind=kind, request_id=key,
            defaults={"id": uid("pi-dispose"), "request_digest": digest({"operation": operation.id, "generation": key}), "status": "prepared"})
        if record.status == "completed":
            return
        if record.status != "prepared":
            raise AiError("旧 Pi 环境停止结果未知", "pi_cleanup_unknown", 409)
        record.status = "sent"
        record.save(update_fields=["status"])
    try:
        result = pi_transport.command({**identity(operation), "command": "dispose", "payload": {}})
        if result.get("status") != "disposed":
            raise AiError("旧 Pi 环境停止结果未知", "pi_cleanup_unknown", 503)
        with mutation():
            record.status, record.response_json, record.completed_at = "completed", canonical({"status": "disposed"}), timezone.now()
            record.save()
    except Exception:
        with mutation():
            record.status, record.error_code, record.completed_at = "unknown", "pi_cleanup_unknown", timezone.now()
            record.save()
        raise


def _resolve_stuck_prewarm_cleanup_dispose(previous_operation, current_operation):
    """Review fix round 4 (F1/F2 residual), corrected in round 5 (R1):
    narrowly closes the freeze risk the F1 generation/dispatch-growth fix
    still left behind. Only ever called from perform() immediately before
    its own dispose_environment(previous, current=op) call, and only has
    an effect when `previous_operation` is itself an environment:prewarm
    operation AND its own control:rotate dispatch for this exact
    `current_operation.generation` is already "unknown" (the idle cleanup
    sweep's own dispose attempt genuinely failed/raised -- see
    cleanup_idle_unprompted_prewarm_sessions's own except branch). Every
    other case (no such dispatch yet, or it is "prepared"/"sent"/
    "completed") returns False immediately and changes nothing --
    dispose_environment() runs exactly as it always has.

    For that one narrow shape, re-sends the identical `dispose` command
    directly (bypassing dispose_environment's own cached-row gate, which
    would otherwise immediately re-raise pi_cleanup_unknown for an
    "unknown" row without ever asking the Runner again) using the same
    operation identity the Runner's own command ledger is keyed on
    (operationId + "dispose", pi_runner/server.py's Ledger.reserve).

    Round 5 correction (R1): the round 4 version of this docstring claimed
    the Runner's own ledger "replays a cached rejection rather than
    re-executing side effects" for this retry -- that was wrong.
    Ledger.reserve() unconditionally raises operation_unknown for *any*
    cached row whose status is "unknown", regardless of command, which
    means this retry got operation_unknown back immediately, never even
    reached session_unavailable/disposed, and the user's first prompt
    still froze exactly as before round 4's fix. Fixed on the Runner side
    instead (Broker.execute()'s own dedicated dispose branch,
    pi_runner/server.py): a dispose command whose cached ledger row is
    already "unknown" now has that row marked "discarded" (with an audit
    event) first -- but only when the
    target workspace is an unprompted prewarm (prewarmUnprompted still
    set, last_seq==0) -- before Ledger.reserve() ever runs, so this call
    reaches a genuinely fresh dispatch instead of the cached rejection.
    Every other unknown dispose (a real, prompted environment) is
    untouched by that Runner-side exception and still gets
    operation_unknown the same as before.

    Two outcomes from that fresh dispatch are both treated as "cleaned"
    here and durably recorded as such on the Django-side control:rotate
    row (so dispose_environment's own future calls, and this function's
    own future calls for the same generation, see a normal "completed"
    row and never touch the Runner again):
    - the Runner now reports {"status": "disposed"} (the dispose that
      previously raised actually went through, just never got recorded
      on this side -- a transport failure after the Runner's own side
      effect, not before it);
    - the Runner reports session_unavailable (no session exists there for
      this workspace_key at all). A prewarm environment never carries any
      business-visible state (last_seq==0 -- prompt() is the only thing
      that ever advances it past 0, and this function is never reached
      for a prewarm operation that ever got that far, since perform()'s
      own `previous` scan only ever considers *this* session's own
      generation history, and a real prompt always rotates past any
      prewarm first) and no imported file, so "no session" is exactly
      equivalent to "already disposed" for this one operation kind --
      never generalized to any other dispose target.

    Any other outcome (a different exception, or a disposed-but-mismatched
    response) is logged and returns False -- dispose_environment() then
    runs normally and raises pi_cleanup_unknown exactly as it already did,
    the same fail-closed behavior as before this fix for a genuinely
    still-unresolved case.
    """
    from .pi_models import PiDispatch
    from .policy import canonical, mutation
    from django.utils import timezone
    if previous_operation.kind != "environment:prewarm":
        return False
    key = "generation-"+str(current_operation.generation)
    record = PiDispatch.objects.filter(operation=previous_operation, kind="control:rotate", request_id=key).first()
    if record is None or record.status != "unknown":
        return False
    from . import pi_transport
    from .pi_transport import DisposeSessionUnavailable
    try:
        result = pi_transport.command({**identity(previous_operation), "command": "dispose", "payload": {}})
        cleaned = result.get("status") == "disposed"
    except DisposeSessionUnavailable:
        cleaned = True
    except Exception:
        logging.getLogger(__name__).exception(
            "pi_worker stuck prewarm cleanup dispose retry failed for operation %s", previous_operation.id)
        return False
    if not cleaned:
        logging.getLogger(__name__).warning(
            "pi_worker stuck prewarm cleanup dispose retry got a non-disposed response for operation %s", previous_operation.id)
        return False
    with mutation():
        current = PiDispatch.objects.select_for_update().get(pk=record.pk)
        if current.status != "unknown":
            # Raced with another resolution of the same row (another
            # worker thread/process) -- whatever it settled to stands;
            # this call still reports success to its own caller since the
            # environment is, either way, no longer "unknown" by the time
            # this returns.
            return current.status == "completed"
        current.status, current.error_code = "completed", ""
        current.response_json, current.completed_at = canonical({"status": "disposed", "resolvedBy": "prewarm_cleanup_retry"}), timezone.now()
        current.save(update_fields=["status", "error_code", "response_json", "completed_at"])
    return True


def handled(result):
    return result.get("status") == "handled" and any(
        isinstance(event, dict) and event.get("type") == "response"
        and event.get("data", event).get("disposition") == "handled" for event in result.get("events", []))


CAPACITY_RETRY_SUFFIX = "-capacity-retry"


def _capacity_retry_client_request_id(original):
    """Deterministic derived clientRequestId for the one auto-requeued retry.

    identifier() only allows [A-Za-z0-9_-]{1,160}; `original` already passed
    that check when its own operation was created, so appending an all-"-"/
    alnum suffix stays inside the same charset. The 160-char ceiling is
    respected by trimming the original, not the suffix, so the suffix
    (and therefore the only-once check in fail_before_prompt below, which
    looks for this exact suffix) is always intact and never silently dropped.
    """
    budget = 160 - len(CAPACITY_RETRY_SUFFIX)
    return original[:budget] + CAPACITY_RETRY_SUFFIX


def _requeue_after_capacity_reclaim(op, session):
    """Called only from inside fail_before_prompt's own mutation(), after it
    has already moved the just-failed op/session into their terminal/idle
    rows but before that transaction commits. Builds exactly one fresh
    PiOperation that repeats op's own user request, so it gets a brand new
    operationId to dispatch create against -- the Runner ledger that just
    cached op's session_limit rejection is keyed on (operationId, command)
    and can never be made to reconsider op itself (see
    _create_with_reclaim_retry's docstring).

    Must not be called more than once for the same original request: a new
    op created here always carries a clientRequestId ending in
    CAPACITY_RETRY_SUFFIX, so if op.client_request_id already carries that
    suffix this returns None without creating anything, and the caller's own
    SessionLimitRejected on the new op falls straight through to the normal
    failure path instead of recursing.

    Must not be called when op carries a businessExecution grant: the
    PiBusinessIntent rows created in pi_service.prompt() are keyed to
    parent_operation=op specifically (pi_business.create_intents), and
    tool_prepare()/admit() re-derives authorization from that exact operation
    id later. Rebinding those intents to a different operation, or creating a
    second set for the new op, is a correctness question this change does not
    take on -- callers must check that case before calling this and let the
    original failure stand untouched when it is true.
    """
    from .pi_models import PiOperation
    from .policy import uid
    if op.client_request_id.endswith(CAPACITY_RETRY_SUFFIX):
        return None
    new_key = _capacity_retry_client_request_id(op.client_request_id)
    session.operation_seq += 1
    new_op = PiOperation.objects.create(id=uid("pi-op"), session=session, client_request_id=new_key,
        request_digest=op.request_digest, kind=op.kind, epoch=op.epoch, generation=op.generation,
        seq=session.operation_seq, actor_role=op.actor_role, scope_json=op.scope_json, model_id=op.model_id,
        model_version=op.model_version, skills_json=op.skills_json, payload_json=op.payload_json)
    session.active_operation_id, session.status = new_op.id, "queued"
    session.save(update_fields=["active_operation_id", "status", "operation_seq"])
    return new_op


def fail_before_prompt(operation, error):
    from .pi_models import PiOperation, PiSession, PiDispatch, PiWorkspace, PiControl
    from . import pi_service as service
    from .policy import mutation, canonical
    with mutation():
        op = PiOperation.objects.select_for_update().get(pk=operation.pk)
        session = PiSession.objects.select_for_update().get(pk=op.session_id)
        capacity = error.code == "pi_session_limit"
        if (op.status not in {"queued", "running", "canceling"} or session.active_operation_id != op.id
                or (session.epoch, session.generation) != (op.epoch, op.generation)
                or session.status not in {"queued", "running", "canceling"}
                or PiDispatch.objects.filter(operation=op, kind__in=["runner:prompt", "model"]).exists()
                or capacity and not PiDispatch.objects.filter(operation=op, kind="runner:create", request_id="create",
                    status="completed", error_code=error.code).exists()):
            return False
        op.status, op.error_code = "canceled" if op.cancel_requested else "failed", error.code
        op.capability_hash, op.lease_token, op.lease_expires_at = "", "", None
        op.save()
        session.status, session.active_operation_id = "idle", ""
        session.save(update_fields=["status", "active_operation_id"])
        workspace = PiWorkspace.objects.filter(session=session).first()
        # Review fix (suggestion, SessionCreatingRejected): needsImageUpgrade
        # is specific to NativeImageUpgradeRequired's own error_code --
        # scoped explicitly here (previously "any non-capacity rejection",
        # which happened to be correct only because NativeImageUpgradeRequired
        # was the only other rejection this function ever saw). A transient
        # "still creating, please retry" rejection has nothing to do with the
        # image needing an upgrade and must never set that flag.
        if workspace and error.code == "workspace_native_image_upgrade_required":
            state = json.loads(workspace.state_json)
            state["capabilities"] = {**state.get("capabilities", {}), "nativeCapabilities": False, "needsImageUpgrade": True}
            workspace.state_json = canonical(state)
            workspace.save(update_fields=["state_json"])
        if capacity and op.kind == "workspace:compact":
            PiControl.objects.filter(operation=op, id=json.loads(op.payload_json).get("controlId"), status="queued").update(
                status="failed", error_code=error.code,
                result_json=canonical({"nativeCompactStarted": False, "source": "signed_create_rejection"}))
        requeued = None
        # Auto-requeue is scoped to: a plain prompt op (never workspace:compact,
        # which is bound to one specific PiControl row and handled above/by its
        # own branch in perform()'s except block), a signed capacity rejection
        # whose reclaim actually freed a shell (not a bare "no candidate"/"every
        # candidate rejected" capacity failure), op.cancel_requested False (a
        # canceled op must stay canceled, not come back as a new queued one),
        # and no businessExecution grant on this op (see
        # _requeue_after_capacity_reclaim's docstring for why).
        if (capacity and op.kind == "prompt" and getattr(error, "reclaimed", False) and not op.cancel_requested
                and not json.loads(op.payload_json).get("businessExecution", {}).get("allowedActions")):
            requeued = _requeue_after_capacity_reclaim(op, session)
        service.event(session, "error", {"code": error.code, "status": op.status, "historyPreserved": True,
            **({"capacityRequeuedOperationId": requeued.id} if requeued else {})}, op)
        if requeued:
            service.event(session, "status", {"status": "queued", "code": "pi_session_limit_capacity_requeued",
                "requeuedFromOperationId": op.id}, requeued)
            # Batch 2 item 6 (user decision): op itself never reached
            # running here (fail_before_prompt only fires before any
            # runner:prompt/model dispatch exists) and is not a genuine
            # failure from the user's own point of view -- it is a
            # transparent capacity retry, continuing as `requeued` instead.
            # A Codex follow-up queued behind the *original* op must move
            # along with it rather than be discarded, or a message the user
            # sent while this op was still merely `queued` (never actually
            # run) would be silently lost on a retry they never even see.
            # PostgreSQL forbids rebinding a dispatch. Retire the old slot
            # and allocate the retry's slot in this same authority transaction.
            pending = service.take_codex_follow_up(op)
            if pending:
                service._queue_codex_follow_up(session, pending["clientRequestId"], pending["payload"], moving=True)
        else:
            service.discard_codex_follow_up(op, "本轮失败：" + error.code, session=session)
        return True


def finish_unstarted_compact(operation):
    """Close only an exact signed control proof that native compact never bound.

    There is no native run or file collection to wait for in this case. Missing,
    mismatched or post-bind evidence retains the normal unknown/terminal path.
    """
    from .pi_models import PiOperation, PiSession, PiControl, PiDispatch
    from .policy import mutation
    from . import pi_service as service
    if operation.kind != "workspace:compact": return False
    with mutation():
        op = PiOperation.objects.select_for_update().get(pk=operation.pk)
        session = PiSession.objects.select_for_update().get(pk=op.session_id)
        control = PiControl.objects.filter(operation=op, id=json.loads(op.payload_json).get("controlId"),
            command="compact", status="failed", epoch=op.epoch, generation=op.generation).first()
        if not control: return False
        proof = json.loads(control.result_json).get("compactPreBindRejection")
        if (not isinstance(proof, dict) or set(proof) != {"operationId", "seq", "modelBound", "code"}
                or proof["operationId"] != op.id or type(proof["seq"]) is not int or proof["seq"] != op.seq
                or proof["modelBound"] is not False or not isinstance(proof["code"], str)
                or proof["code"] != control.error_code): return False
        if (op.status not in {"running", "canceling"} or session.active_operation_id != op.id or session.generation != op.generation
                or session.epoch != op.epoch or session.status not in {"running", "canceling"}
                or PiDispatch.objects.filter(operation=op, kind__in=["model", "runner:prompt"]).exists()
                or not PiDispatch.objects.filter(operation=op, kind="runner:workspace", request_id=control.id, status="completed").exists()):
            return False
        service.principal_for(op)
        op.status, op.error_code, op.capability_hash, op.lease_token, op.lease_expires_at = "canceled" if op.cancel_requested else "failed", proof["code"], "", "", None
        op.save()
        session.status, session.active_operation_id = "idle", ""
        session.save(update_fields=["status", "active_operation_id"])
        service.event(session, "status", {"status": op.status, "code": proof["code"],
            "controlId": control.id, "nativeCompactStarted": False, "historyPreserved": True}, op)
        return True


ON_DEMAND_RECLAIM_IDLE_SECONDS = 3600


def on_demand_reclaim_idle_seconds():
    seconds = int(os.getenv("PI_ON_DEMAND_RECLAIM_IDLE_SECONDS", str(ON_DEMAND_RECLAIM_IDLE_SECONDS)))
    if not 60 <= seconds <= 86400:
        raise ValueError("PI_ON_DEMAND_RECLAIM_IDLE_SECONDS out of bounds")
    return seconds


def _create_with_reclaim_retry(op, payload):
    """Dispatch create; on a signed, side-effect-free session_limit rejection,
    try candidate idle shells in oldest-first order -- skipping any that are
    not actually reclaimable (wrong image, not really stopped, etc.) -- until
    exactly one reclaim succeeds (never this operation's own session). A
    pi_reclaim_unknown result, or any other non-AiError exception, stops the
    candidate scan immediately: it is never routed around by moving to the
    next candidate. No candidate at all, or every scanned candidate rejected,
    leaves reclaimed False.

    The Runner's own command ledger (pi_runner/server.py Ledger.reserve) is
    keyed on (operationId, command) alone -- it has no notion of Django's
    request_id. Re-dispatching "create" for this same op under any request_id
    therefore just replays the cached session_limit rejection and can never
    observe the capacity a successful reclaim just freed. So this never
    retries create for op itself: it always re-raises the original
    SessionLimitRejected (for fail_before_prompt's existing capacity judgment,
    keyed on the first, unmodified request_id="create" dispatch), with
    `reclaimed` set on the exception so the caller can decide whether to queue
    a fresh operation that actually gets a new operationId to dispatch against.
    """
    from django.utils import timezone
    from . import pi_transport
    try:
        return runner_dispatch(op, "create", payload)
    except pi_transport.SessionLimitRejected as rejection:
        from . import pi_workspace
        from .policy import AiError
        idle_since = timezone.now() - timedelta(seconds=on_demand_reclaim_idle_seconds())  # Runner's own idleSeconds stop timeout.
        candidates = pi_workspace.idle_reclaim_candidates(idle_since=idle_since,
            scan_limit=pi_workspace.RECLAIM_SCAN_BOUND, exclude_session_id=op.session_id)
        reclaimed = False
        for candidate in candidates:
            try:
                reclaimed = pi_workspace.reclaim_one_idle_session(candidate.id)
            except AiError as error:
                logging.getLogger(__name__).info(
                    "pi create-retry: session %s result unknown (%s), stopping candidate scan", candidate.id, error.code)
                break
            except Exception:
                logging.getLogger(__name__).exception(
                    "pi create-retry: unexpected error reclaiming session %s, stopping candidate scan", candidate.id)
                break
            if reclaimed:
                break
        rejection.reclaimed = reclaimed
        raise


MAX_CONTAINER_INPUT_FILES = 20
MAX_V1_INPUT_BYTES = 7 * 1024 * 1024
SKILL_BUNDLE_ID = "sys-skill-packages"
SKILL_BUNDLE_FILENAME = "enabled_skill_packages.zip"
PROJECT_BUNDLE_ID = "sys-project-files"
PROJECT_BUNDLE_FILENAME = "project_files.zip"


def _append_system_materialized_files(op, principal, payload, files, *, v2: bool, quota_checked: bool = False):
    """Materialize domain-permitted enabled skill packages & active owner project files into bounded input zips.

    Runs strictly outside policy.mutation() locks and respects both v1 (<=7 MiB inline import) and
    Codex v2 (quota + 512 KiB write_part + exact 4-key INPUT_FIELDS summary) container contracts.
    """
    import tempfile
    from . import codex_artifacts, pi_service as service, projects, skill_packages
    from .policy import AiError, canonical
    from .skill_package_models import AiSkillPackage

    if len(files) >= MAX_CONTAINER_INPUT_FILES:
        return files

    bundles: list[tuple[str, str, bytes]] = []
    with tempfile.TemporaryDirectory(prefix="teruisi-sys-mount-") as tmp_root:
        tmp_base = Path(tmp_root).resolve()
        if AiSkillPackage.objects.filter(enabled=True).exists():
            try:
                allowed_domains = skill_packages.allowed_skill_domains_for_principal(principal)
                tmp_skills_dir = tmp_base / "skills"
                manifest = skill_packages.materialize_enabled_packages(
                    tmp_skills_dir,
                    allowed_domains=allowed_domains,
                    max_total_bytes=4 * 1024 * 1024,
                )
                if manifest.get("packageCount", 0) > 0:
                    zip_bytes = skill_packages.build_deterministic_zip(tmp_skills_dir)
                    if zip_bytes:
                        bundles.append((SKILL_BUNDLE_ID, SKILL_BUNDLE_FILENAME, zip_bytes))
            except (AiError, ValueError, OSError) as exc:
                logging.getLogger(__name__).warning(
                    "pi_worker skipping skill package mount for session %s op %s: %s",
                    op.session_id,
                    op.id,
                    exc,
                )

        is_ephemeral = bool(payload.get("ephemeral")) or service.is_session_ephemeral(op.session)
        selection = payload.get("shopSelection")
        if not is_ephemeral and selection is None:
            explicit_pid = payload.get("projectId") if isinstance(payload.get("projectId"), str) else None
            bound_project_id = projects.resolve_agent_bound_project_id(
                op.session_id,
                principal,
                explicit_project_id=explicit_pid,
                is_ephemeral=False,
                selection=None,
            )
            if bound_project_id:
                try:
                    project = projects._get_project(bound_project_id, principal)
                    if project.status == "active":
                        tmp_proj_dir = tmp_base / "project_files"
                        written = projects.materialize_project_files(
                            bound_project_id,
                            tmp_proj_dir,
                            principal,
                            max_total_bytes=2 * 1024 * 1024,
                        )
                        if written:
                            proj_manifest = {
                                "schemaVersion": 1,
                                "projectId": project.id,
                                "projectName": project.name,
                                "fileCount": len(written),
                                "files": [
                                    {
                                        "id": item["id"],
                                        "fileName": item["fileName"],
                                        "materializedName": item["materializedName"],
                                        "sizeBytes": item["sizeBytes"],
                                        "sha256": item["sha256"],
                                        "truncated": item["truncated"],
                                    }
                                    for item in written
                                ],
                            }
                            (tmp_proj_dir / "manifest.json").write_text(
                                canonical(proj_manifest), encoding="utf-8"
                            )
                            zip_bytes = skill_packages.build_deterministic_zip(tmp_proj_dir)
                            if zip_bytes:
                                bundles.append((PROJECT_BUNDLE_ID, PROJECT_BUNDLE_FILENAME, zip_bytes))
                except (AiError, ValueError, OSError) as exc:
                    logging.getLogger(__name__).warning(
                        "pi_worker skipping project file mount for session %s project %s: %s",
                        op.session_id,
                        bound_project_id,
                        exc,
                    )

    if not bundles:
        return files

    v2_quota_ok = bool(quota_checked)
    for sys_id, zip_name, zip_bytes in bundles:
        if len(files) >= MAX_CONTAINER_INPUT_FILES:
            break
        size = len(zip_bytes)
        if size <= 0:
            continue
        sha = hashlib.sha256(zip_bytes).hexdigest()
        bundle_id = f"{sys_id}-{sha[:24]}"
        current_bytes = sum(int(item.get("sizeBytes") or 0) for item in files)
        if not v2:
            if current_bytes + size > MAX_V1_INPUT_BYTES:
                continue
            files.append({
                "id": bundle_id,
                "fileName": zip_name,
                "mimeType": "application/zip",
                "sizeBytes": size,
                "sha256": sha,
                "base64": base64.b64encode(zip_bytes).decode("ascii"),
            })
        else:
            if size > codex_artifacts.MAX_FILE or current_bytes + size > codex_artifacts.MAX_ROUND:
                continue
            if not v2_quota_ok:
                service.principal_for_work(op)
                capacity = codex_artifacts._command(op, {"action": "quota"}).get("capacity")
                if capacity is not True:
                    logging.getLogger(__name__).info(
                        "pi_worker skipping v2 system bundle mount due to workspace capacity for op %s",
                        op.id,
                    )
                    break
                v2_quota_ok = True
            summary = {"id": bundle_id, "fileName": zip_name, "sizeBytes": size, "sha256": sha}
            for offset in range(0, size, codex_artifacts.PART):
                chunk = zip_bytes[offset : offset + codex_artifacts.PART]
                part_idx = offset // codex_artifacts.PART
                service.principal_for_work(op)
                reply = codex_artifacts._command(
                    op,
                    {
                        **summary,
                        "action": "write_part",
                        "part": part_idx,
                        "base64": base64.b64encode(chunk).decode("ascii"),
                    },
                )
                codex_artifacts._check_part(reply, part_idx, sha)
            files.append(summary)
    return files


def perform(op, stopped=None):
    from .pi_models import PiOperation, PiFile, PiSession, PiDispatch
    from .pi_gateway import freeze
    from . import pi_service as service, pi_transport
    from .policy import AiError, mutation, canonical
    stopped = stopped or threading.Event()
    heartbeat_stopped = threading.Event()
    renewer = threading.Thread(target=heartbeat, args=(op, heartbeat_stopped), name="pi-operation-heartbeat", daemon=True)
    renewer.start()
    # Batch 2 item 2: guarded at None here so the finally block below can
    # always safely call concurrency.shutdown() even if an exception struck
    # before the real engine=="codex" assignment further down ever ran
    # (e.g. principal_for() itself raising) -- shutdown() on a None is
    # simply skipped, never attempted.
    concurrency = None
    try:
        principal = service.principal_for(op)
        previous = PiOperation.objects.filter(session_id=op.session_id, generation__lt=op.generation).order_by("-generation", "-seq").first()
        if previous:
            # Review fix round 4 (F1/F2 residual): a stuck "unknown"
            # control:rotate row left behind by the idle cleanup sweep's
            # own failed dispose attempt (see cleanup_idle_unprompted_
            # prewarm_sessions's own except branch and
            # _resolve_stuck_prewarm_cleanup_dispose's own docstring) must
            # never freeze the user's real first prompt just because a
            # purely backend-initiated cleanup of an invisible prewarm
            # environment did not resolve cleanly. Narrowly scoped to
            # `previous.kind == "environment:prewarm"`; every other
            # dispose target (a real prior generation this session's own
            # user actually used) is untouched and keeps the exact same
            # fail-closed dispose_environment() call as before.
            if not _resolve_stuck_prewarm_cleanup_dispose(previous, op):
                dispose_environment(previous, current=op)
        gateway = gateway_capability(op)
        payload = json.loads(op.payload_json)
        if op.kind == "workspace:compact":
            payload = {"fileIds": [], **payload, "skillIds": [item["id"] for item in json.loads(op.skills_json)]}
        # Contract 4.6: the operation's own payload_json is the one source
        # prompt() (contract 4.5) already wrote `engine` into -- read it
        # straight, no re-derivation through engine_for()'s PiEvent fallback
        # (that fallback only exists for a session that has never had a
        # prompt sent at all, which can never be true for an operation this
        # worker is already running).
        engine = payload.get("engine", "pi")
        # Batch 2 item 2 (user decision): created once for this operation's
        # whole perform() run (never per bridge() call -- in-flight
        # requestId tracking must survive across the outer while loop's
        # repeated polling, see CodexBridgeConcurrency's own docstring),
        # and only for engine=="codex"; a Pi operation passes concurrency=
        # None into every bridge() call below, which keeps bridge()'s
        # exact old fully-synchronous behavior for Pi (the admission fence
        # in pi_gateway.execute() already guarantees Pi never has more
        # than one live dispatch at once, so there is no concurrency
        # opportunity to take for it regardless).
        from .pi_gateway import CODEX_MAX_CONCURRENT_MODEL_DISPATCHES
        concurrency = CodexBridgeConcurrency(CODEX_MAX_CONCURRENT_MODEL_DISPATCHES) if engine == "codex" else None
        selected = json.loads(op.skills_json)
        from .configuration import resolve_model
        from .model_capabilities import options
        model = resolve_model(op.model_id)
        from .pi_workspace import effective_model
        model = effective_model(model, payload.get("thinkingLevel", ""))
        model_options = options(model)
        from .pi_native import model_binding as native_model_binding
        model_binding = native_model_binding(model, payload.get("thinkingLevel", ""))
        # Contract 4.6: "Codex 会话的 skillIds 固定为 []，version 固定为
        # '1.0.0'" -- a Codex session never selects a Pi skill bundle at
        # all (prompt()'s own engine=="codex" gate already rejects a
        # non-empty skillIds/skillRefs before an operation like this one
        # could ever exist), so Runner's Broker.create (server.py) never
        # needs to resolve a real skill_bundles[version] manifest for it.
        skill_ids = [] if engine == "codex" else payload["skillIds"]
        version = "1.0.0" if engine == "codex" else (
            selected[0].get("packageVersion", selected[0]["version"]) if selected else os.getenv("PI_SKILL_VERSION", "1.0.0"))
        create_payload = {"admission": native_admission(op), "gateway": gateway, "skillIds": skill_ids, "skillVersion": version,
            "model": model_binding, "engine": engine,
            **({"compactControlId": payload["controlId"]} if op.kind == "workspace:compact" else {})}
        created = _create_with_reclaim_retry(op, create_payload)
        advertised = created.get("skills", created.get("state", {}).get("skills", []))
        if selected:
            if any("packageVersion" in item for item in selected) and created.get("state", {}).get("skillVersion") != version:
                raise AiError("Pi 运行器未确认所选技能包版本", "pi_skills_mismatch", 503)
            if not isinstance(advertised, list):
                raise AiError("Pi 技能证明缺失", "pi_skills_mismatch", 503)
            available = {item.get("id"): item for item in advertised if isinstance(item, dict)}
            if any(item["id"] not in available or any(available[item["id"]].get(k) != item[k] for k in ("version", "sha256", "resources")) for item in selected):
                raise AiError("Pi 技能版本或资源哈希不匹配", "pi_skills_mismatch", 503)
            commands = created.get("state", {}).get("commands", [])
            discovered = {command.get("name") for command in commands if isinstance(command, dict) and command.get("source") == "skill"}
            if not {"skill:"+item["id"] for item in selected} <= discovered:
                raise AiError("Pi 未发现选定技能命令", "pi_skills_mismatch", 503)
        from .policy import canonical, digest, mutation, uid
        from .pi_models import PiDispatch
        from django.utils import timezone
        loaded = [{key: item[key] for key in ("id", "packageVersion", "version", "sha256") if key in item} for item in selected]
        with mutation():
            session = PiSession.objects.select_for_update().get(pk=op.session_id)
            PiDispatch.objects.create(id=uid("pi-skills-loaded"), operation=op, kind="control:skills_loaded", request_id="skills",
                request_digest=digest(selected), response_json=canonical({"skills": loaded}), status="completed", completed_at=timezone.now())
            service.event(session, "skills_loaded", {"skills": loaded}, op)
        from . import codex_artifacts
        v2 = engine == "codex" and payload.get("artifactProtocol") == 2
        files = []
        if v2:
            if created.get("artifactProtocol") != 2 or not codex_artifacts.enabled():
                raise AiError("运行器尚未开启分片文件支持", "codex_artifacts_unavailable", 409)
            try:
                files = codex_artifacts.send_inputs(op, payload["fileIds"])
            except service.PiWorkCanceled as error:
                raise AiError("已在派发前取消", "pi_canceled_before_prompt", 409) from error
        else:
            for file_id in payload["fileIds"]:
                data = service.download(file_id, principal, content=True, codex_input=engine == "codex")
                files.append({"id": file_id, "sizeBytes": PiFile.objects.values_list("size_bytes", flat=True).get(pk=file_id), **data})
        from .pi_native import handoff_file
        for handoff_id in payload.get("handoffIds", []):
            files.append(handoff_file(handoff_id, op, principal))
        if op.kind != "workspace:compact":
            try:
                _append_system_materialized_files(
                    op,
                    principal,
                    payload,
                    files,
                    v2=v2,
                    quota_checked=v2,
                )
            except service.PiWorkCanceled as error:
                raise AiError("已在派发前取消", "pi_canceled_before_prompt", 409) from error
        from .pi_gateway import remaining_seconds
        remaining_ms = max(1, int(remaining_seconds(op)*1000))
        if op.kind == "workspace:compact":
            from .pi_models import PiControl
            from . import pi_workspace
            control = PiControl.objects.get(id=payload["controlId"], operation=op)
            with mutation():
                if control.status != "queued":
                    raise AiError("压缩控制已派发，禁止重放", "pi_control_unknown", 409)
                service.principal_for_work(op)
                control.status = "sent"; control.save(update_fields=["status"])
            accepted = runner_dispatch(op, "workspace", {"action": "control", "controlId": control.id, "controlSeq": control.control_seq,
                "command": "compact", "payload": {"gateway": gateway, "model": model_binding, "timeoutMs": remaining_ms,
                    "admission": native_admission(op),
                    **json.loads(control.payload_json)}}, request_id=control.id)
            receipt = accepted.get("control")
            if not isinstance(receipt, dict):
                raise AiError("压缩回执缺失", "pi_control_unknown", 503)
            with mutation(): pi_workspace._known_result(control, receipt)
        else:
            accepted = runner_dispatch(op, "prompt", {"admission": native_admission(op), "message": payload["message"], "skillIds": payload["skillIds"], "gateway": gateway, "files": files,
                "model": model_binding, "timeoutMs": remaining_ms, **({"artifactProtocol": 2} if v2 else {})})
        settled = ingest(op, accepted) or handled(accepted)
        if finish_unstarted_compact(op): return
        result = accepted
        aborted = False
        fast_poll_until = time.monotonic() + 2.5
        transient_state_failures = 0
        while not stopped.is_set():
            current = PiOperation.objects.get(pk=op.pk)
            if finish_unstarted_compact(op): return
            # G6 (reviewer finding, 2026-12-07): a pool-thread failure
            # (captured on `concurrency` by CodexBridgeConcurrency._run, not
            # yet raised on this main thread) must surface here, on *this*
            # pass, before principal_for(current) runs -- not after, the way
            # the old ordering (principal_for always first) and the only
            # other raise_first_error() call site (inside the `elif not
            # current.cancel_requested` branch further down, reached after
            # principal_for already ran this same pass) left it. A worker
            # thread's own execute() failure leaves `current`/op still
            # "running" in the DB -- nothing about it makes principal_for
            # itself fail -- so with the old ordering the real error (and
            # its real error code) just sat captured for one extra pass
            # with no visible effect, while a completely unrelated
            # later-pass principal_for failure (e.g. this same operation's
            # own capability window naturally elapsing) would have reached
            # freeze() first and recorded the generic "permission_changed"
            # reason, masking the worker thread's real failure entirely.
            # Only ever has an effect for engine=="codex": concurrency is
            # None for every Pi operation (perform() only constructs one
            # when engine=="codex"), so this is a no-op there, same as
            # every other raise_first_error() call site.
            if concurrency is not None:
                concurrency.raise_first_error()
            service.principal_for(current)
            from .pi_gateway import remaining_seconds
            remaining_seconds(current)
            if op.kind == "workspace:compact":
                # Accepted is not evidence that the async compact bound a run.
                # Read its original workspace/control before native state, whose
                # operation mismatch fence still belongs to the previous run.
                observed = pi_transport.command({**identity(op), "command": "workspace", "payload": {"action": "state"}})
                ingest(op, observed)
                if finish_unstarted_compact(op): return
                if observed.get("workspace", {}).get("activeOperationId") != op.id:
                    stopped.wait(.5)
                    continue
            if current.cancel_requested and not aborted:
                # Stop always clears the native queue before abort. A clear
                # failure remains recorded but must never prevent stopping.
                # Any Exception here is swallowed on purpose (not just AiError):
                # the realistic failure is the mutation() block below losing
                # its DB connection (e.g. OperationalError), not a concurrent
                # collision -- this row is serialized by mutation()'s single-row
                # FOR UPDATE, so two stops can never race here. Note this except
                # only saves the clear_queue step itself: if runner_dispatch for
                # "workspace" fails instead, freeze() already marks the op/dispatch
                # unknown before the exception reaches here, and the abort call
                # below will then be rejected by principal_for (status no longer
                # running/canceling) -- catching wider would not recover that case.
                # Logged, not silent, so a failure here is still visible.
                try:
                    with mutation():
                        from .pi_workspace import _workspace
                        stop_session = PiSession.objects.select_for_update().get(pk=op.session_id)
                        stop_workspace = _workspace(stop_session)
                        stop_workspace.control_seq += 1
                        stop_workspace.save(update_fields=["control_seq"])
                        stop_seq = stop_workspace.control_seq
                    runner_dispatch(op, "workspace", {"action": "control", "controlId": "stop-clear-"+op.id,
                        "controlSeq": stop_seq, "command": "clear_queue", "payload": {}}, request_id="stop-clear-queue")
                except Exception:
                    logging.getLogger(__name__).exception(
                        "pi_worker stop-clear-queue failed for operation %s; continuing to abort", op.id)
                result = runner_dispatch(op, "abort", {})
                settled = ingest(op, result) or handled(result) or settled
                aborted = True
            elif not current.cancel_requested:
                if result.get("pendingGatewayRequests"):
                    fast_poll_until = max(fast_poll_until, time.monotonic() + 1.5)
                bridge(op, result, engine=engine, concurrency=concurrency)
                # Batch 2 item 2: a worker thread's own exception (anything
                # pi_gateway.execute() or runner_dispatch() itself raised
                # inside _codex_model_worker) is captured on
                # CodexBridgeConcurrency, never raised directly on that
                # background thread -- surfaced here, every pass, so it
                # reaches this same try block's outer except Exception
                # handler (and therefore freeze()) with no more delay than
                # the old fully-synchronous bridge() call already had
                # (that one would have raised inline, on this exact line,
                # the very first time execute() failed). G6: this is now the
                # *second* raise_first_error() call each pass, not the only
                # one -- the loop-top call above catches anything already
                # captured before principal_for runs this pass; this one
                # still catches anything a worker thread raises during or
                # immediately after this pass's own bridge() submission, so
                # it is never left for only the *next* pass's loop-top call
                # to notice. raise_first_error() pops and clears the stored
                # error under its own lock, so the two call sites can never
                # both raise the same captured error.
                if concurrency is not None:
                    concurrency.raise_first_error()
                # A stop can arrive inside a bridge call or its catalog lookup.
                # Send abort before state polling or admitting the next request.
                if PiOperation.objects.get(pk=op.pk).cancel_requested:
                    continue
            if settled and complete(op, result):
                # ACK is cleanup after durable terminal evidence. A failed ACK
                # never replays prompt or changes the terminal business result.
                if v2:
                    terminal = PiOperation.objects.only("status", "error_code").get(pk=op.pk)
                    if terminal.status != "canceled" and terminal.error_code != "payload_too_large":
                        try:
                            codex_artifacts.acknowledge(op, result["terminalReceipt"]["files"])
                        except AiError:
                            logging.getLogger(__name__).warning("Codex artifact cleanup not confirmed for %s", op.pk)
                try:
                    pi_transport.command({**identity(op), "command": "ack", "payload": {}})
                except AiError:
                    pass
                # Batch 2 item 6 (user decision, queued follow-up): complete()
                # above already flipped the session back to idle with no
                # active operation -- exactly the point a queued Codex
                # follow-up (pi_service.take_codex_follow_up, batch 2 item 6)
                # is meant to resume at (only when this operation itself
                # ended "succeeded" -- the user's own decision: any other
                # outcome discards the queued message with a notice instead
                # of auto-continuing, see _settle_codex_follow_up). Only
                # ever attempted for a `prompt` operation on an
                # engine=="codex" session: a workspace:compact operation's
                # own payload has no "engine" key at all under the Codex
                # gate (prompt() rejects skills/businessExecution/non-
                # execute-mode for Codex, and compact is dispatched through
                # a different path entirely), so this never fires for it; a
                # Pi session never has anything queued because pi_service.
                # prompt() only ever calls _queue_codex_follow_up when
                # engine == "codex" in the first place. Any failure here (a
                # stale/rotated queue entry, a now-frozen session, a
                # resolve_model error) is swallowed the same way the ack
                # failure just above is -- a lost follow-up is reported back
                # to the user as a dropped queued message (contract: "会话被
                # 冻结/关闭时排队消息丢弃并在界面说明"), never a reason to
                # fail this already-completed operation's own worker pass.
                # op's own in-memory .status is never refreshed by the loop
                # above (complete() updates the DB row through its own,
                # separate `current` local); read the real terminal status
                # fresh here rather than trust a possibly-stale attribute.
                if engine == "codex" and op.kind == "prompt":
                    terminal_status = PiOperation.objects.only("status").get(pk=op.pk).status
                    _settle_codex_follow_up(op, succeeded=terminal_status == "succeeded")
                return
            session = PiSession.objects.get(pk=op.session_id)
            expected_event_seq = session.runner_event_seq
            try:
                result = pi_transport.command({**identity(op), "command": "state", "payload": {"afterEventSeq": expected_event_seq}})
                transient_state_failures = 0
            except pi_transport.StatePollTransientError:
                if transient_state_failures >= len(STATE_POLL_TRANSIENT_BACKOFFS):
                    raise
                if not _verify_state_poll_retry_invariants(op, expected_event_seq, stopped):
                    raise
                delay = STATE_POLL_TRANSIENT_BACKOFFS[transient_state_failures]
                transient_state_failures += 1
                from .pi_gateway import remaining_seconds
                remaining = remaining_seconds(op)
                if remaining <= 0:
                    raise
                logging.getLogger(__name__).warning(
                    "pi_worker transient state poll failure (%d/%d) for operation %s; retrying after %.1fs",
                    transient_state_failures,
                    len(STATE_POLL_TRANSIENT_BACKOFFS),
                    op.id,
                    delay,
                )
                if stopped.wait(min(delay, remaining)):
                    break
                if not _verify_state_poll_retry_invariants(op, expected_event_seq, stopped):
                    raise
                result = {}
                continue
            if result.get("status") == "unknown":
                raise AiError("PiRunner 执行结果未知", "pi_runner_unknown", 503)
            settled = ingest(op, result) or handled(result) or (op.kind == "workspace:compact" and result.get("status") in {"settled", "handled", "failed", "aborted"}) or settled
            if result.get("events") or result.get("pendingGatewayRequests"):
                fast_poll_until = max(fast_poll_until, time.monotonic() + 1.5)
            stopped.wait(0.05 if time.monotonic() < fast_poll_until else 0.35)
        freeze(op, "pi_worker_stopped")
    except Exception as error:
        if getattr(error, "code", "") == "pi_compact_create_rejected" and op.kind == "workspace:compact":
            from .pi_models import PiControl
            with mutation():
                current = PiOperation.objects.select_for_update().get(pk=op.pk)
                session = PiSession.objects.select_for_update().get(pk=op.session_id)
                control = PiControl.objects.filter(operation=current, id=json.loads(current.payload_json).get("controlId"), status="queued").first()
                if (control and current.status in {"running", "canceling"} and session.active_operation_id == current.id
                        and PiDispatch.objects.filter(operation=current, kind="runner:create", status="completed", error_code=error.code).exists()
                        and not PiDispatch.objects.filter(operation=current, kind__in=["model", "runner:workspace", "runner:prompt"]).exists()):
                    control.status, control.error_code = "failed", error.code
                    control.result_json = canonical({"nativeCompactStarted": False, "source": "signed_create_rejection"})
                    control.save(update_fields=["status", "error_code", "result_json"])
                    current.status, current.error_code = "canceled" if current.cancel_requested else "failed", error.code
                    current.capability_hash, current.lease_token, current.lease_expires_at = "", "", None
                    current.save()
                    session.status, session.active_operation_id = "idle", ""
                    session.save(update_fields=["status", "active_operation_id"])
                    service.event(session, "status", {"status": current.status, "code": error.code, "nativeCompactStarted": False}, current)
                else:
                    freeze(op, "pi_compact_create_rejection_unmatched")
        elif (isinstance(error, (pi_transport.NativeImageUpgradeRequired, pi_transport.SessionLimitRejected, pi_transport.SessionCreatingRejected))
                or getattr(error, "code", "") in {"codex_artifacts_unavailable", "workspace_capacity"}):
            if not fail_before_prompt(op, error):
                freeze(op, "pi_create_rejection_unmatched")
        elif getattr(error, "code", "") == "pi_canceled_before_prompt":
            try:
                dispose_environment(op)
                from .policy import mutation
                discard_pending = False
                with mutation():
                    current = PiOperation.objects.select_for_update().get(pk=op.pk)
                    session = PiSession.objects.select_for_update().get(pk=op.session_id)
                    if (current.cancel_requested and not PiDispatch.objects.filter(operation=op, kind="runner:prompt").exists()
                            and session.active_operation_id == op.id):
                        current.status, current.capability_hash, current.lease_token, current.lease_expires_at = "canceled", "", "", None
                        current.save()
                        session.status, session.active_operation_id = "idle", ""
                        session.save()
                        service.event(session, "status", {"status": "canceled"}, current)
                        discard_pending = True
                # Batch 2 item 6 (user decision): op is now terminal
                # (canceled) outside the normal complete()-based path (this
                # is the same "operation never got far enough to reach
                # perform()'s own complete() call at all" class of exit as
                # fail_before_prompt and abort()'s own synchronous
                # queued-cancel branch) -- discard_codex_follow_up() does
                # its own locking, called after the transition above has
                # committed, same ordering fail_before_prompt already uses.
                if discard_pending:
                    service.discard_codex_follow_up(op, "本轮已停止")
            except Exception:
                freeze(op, "pi_cleanup_unknown")
        else:
            from django.db import DatabaseError
            freeze(op, getattr(error, "code", "pi_worker_database_unknown" if isinstance(error, DatabaseError) else "pi_worker_unknown"))
            if op.kind == "workspace:compact":
                from .pi_models import PiControl
                with mutation():
                    PiControl.objects.filter(operation=op, status__in=["queued", "sent", "accepted"]).update(status="unknown", error_code=getattr(error, "code", "pi_control_unknown"))
    finally:
        # Batch 2 item 2: blocks only as long as any already-submitted
        # codex_model worker takes to finish its own runner_dispatch()/
        # dispatch-row update (never cancels mid-write -- see
        # CodexBridgeConcurrency.shutdown's own docstring) -- must happen
        # before dispose_environment() below, which tears down this
        # operation's Runner-side environment and must never race a
        # worker thread still calling runner_dispatch() against it.
        if concurrency is not None:
            concurrency.shutdown()
            # Suggestion item (2026-12-07 review): shutdown(wait=True) can
            # let one more worker thread finish (and capture a fresh
            # _first_error) after every raise_first_error() call site in
            # the loop above has already run for the last time this pass --
            # the operation itself has already reached its own terminal
            # transition by the time this finally block runs (either the
            # try block's own normal return, or one of the except branches
            # above already called freeze()/fail_before_prompt()/etc.), so
            # raising here would arrive too late to change that outcome;
            # logged instead, so a genuinely late failure is still visible
            # rather than silently discarded by this last shutdown() call.
            late_error = concurrency.raise_first_error_or_none()
            if late_error is not None:
                logging.getLogger(__name__).error(
                    "pi_worker codex model worker raised after the last in-loop raise_first_error() check for operation %s; "
                    "operation already reached its own terminal outcome, error reported here only", op.id,
                    exc_info=late_error)
        heartbeat_stopped.set()
        renewer.join(timeout=2)
        if stopped.is_set():
            try:
                dispose_environment(op)
            except Exception:
                pass  # The original operation and cleanup dispatch stay unknown.


def export_loop(stopped):
    from django.db import connections
    try:
        return _export_loop(stopped)
    finally:
        connections.close_all()


def _export_loop(stopped):
    from django.db import close_old_connections
    from django.utils import timezone
    from .pi_models import PiExport, PiDispatch
    from . import pi_exports
    from .policy import mutation
    while not stopped.is_set():
        close_old_connections()
        if not ensure_loop_connection(stopped):
            break
        with mutation():
            PiExport.objects.filter(status="running", updated_at__lt=timezone.now()-timedelta(minutes=5)).update(status="failed", error_code="pi_export_worker_lost")
        cleanup = PiDispatch.objects.filter(kind="control:freeze", status="prepared").select_related("operation__session").order_by("created_at").first()
        if cleanup:
            try:
                dispose_environment(cleanup.operation)
            except Exception:
                pass
        from . import pi_business
        action = pi_business.claim()
        if action:
            pi_business.perform(action, stopped)
        pi_business.observe_pending_n8n(stopped)
        row = pi_exports.claim()
        if row:
            try:
                pi_exports.perform(row)
            except Exception:
                pass
        else:
            stopped.wait(.5)


def reclaim_settings():
    """Bounded, validated knobs for the periodic stopped-shell reclaim sweep."""
    interval = int(os.getenv("PI_RECLAIM_SWEEP_SECONDS", "900"))
    idle_seconds = int(os.getenv("PI_RECLAIM_IDLE_SECONDS", str(24 * 3600)))
    limit = int(os.getenv("PI_RECLAIM_BATCH_LIMIT", "4"))
    if not 60 <= interval <= 24 * 3600:
        raise SystemExit("PI_RECLAIM_SWEEP_SECONDS out of bounds")
    if not 300 <= idle_seconds <= 30 * 24 * 3600:
        raise SystemExit("PI_RECLAIM_IDLE_SECONDS out of bounds")
    if not 1 <= limit <= 32:
        raise SystemExit("PI_RECLAIM_BATCH_LIMIT out of bounds")
    return interval, idle_seconds, limit


def reclaim_loop(stopped, interval, idle_seconds, limit):
    from django.db import connections
    try:
        return _reclaim_loop(stopped, interval, idle_seconds, limit)
    finally:
        connections.close_all()


def _reclaim_loop(stopped, interval, idle_seconds, limit):
    from django.db import close_old_connections
    while not stopped.wait(interval):
        close_old_connections()
        if not ensure_loop_connection(stopped):
            break
        try:
            from . import pi_workspace
            reclaimed = pi_workspace.auto_reclaim_idle(idle_seconds=idle_seconds, limit=limit)
            if reclaimed:
                logging.getLogger(__name__).info("pi auto-reclaim swept %d stopped shell(s)", reclaimed)
        except Exception:
            # One bad sweep must never stop future sweeps or the queue worker.
            logging.getLogger(__name__).exception("pi auto-reclaim sweep failed")


def lifecycle_control(path, token, stopped):
    while not stopped.wait(.25):
        try:
            value = json.loads(path.read_bytes())
            if (set(value) != {"version", "token", "intent"} or value["version"] != 1
                    or value["token"] != token or value["intent"] not in {"running", "stop"}):
                stopped.set()
            elif value["intent"] == "stop":
                stopped.set()
        except (OSError, ValueError, TypeError):
            stopped.set()


def concurrency_limit():
    """Bounded concurrency ceiling for active Pi/Codex operation threads."""
    try:
        raw = int(os.getenv("PI_WORKER_MAX_CONCURRENT_OPERATIONS", "4"))
    except ValueError as error:
        raise SystemExit("PI_WORKER_MAX_CONCURRENT_OPERATIONS must be an integer") from error
    if not 1 <= raw <= 32:
        raise SystemExit("PI_WORKER_MAX_CONCURRENT_OPERATIONS out of bounds")
    return raw


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--control-file")
    parser.add_argument("--control-token")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    import django
    django.setup()
    from django.conf import settings
    from django.db import close_old_connections
    if settings.DJANGO_PROCESS_ROLE != "ai_writer":
        raise SystemExit("Pi worker requires the independent AI writer runtime configuration")
    gateway_url()
    reclaim_interval, reclaim_idle_seconds, reclaim_limit = reclaim_settings()
    prewarm_cleanup_interval, prewarm_cleanup_idle_seconds, prewarm_cleanup_limit = prewarm_cleanup_settings()
    max_concurrent_ops = concurrency_limit()
    if args.check:
        from .pi_transport import secret
        from .pi_service import skills
        from .policy import authority
        authority()
        secret()
        values = skills()
        print(json.dumps({"status": "verified", "queue": "pi", "providerCalls": 0,
            "skillVersion": values[0]["packageVersion"] if values else None}, separators=(",", ":")))
        return
    stopped = threading.Event()
    if bool(args.control_file) != bool(args.control_token):
        raise SystemExit("Pi lifecycle identity is incomplete")
    if args.control_file:
        path = Path(args.control_file)
        if not path.is_absolute() or path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size>2048:
            raise SystemExit("Pi lifecycle control file is invalid")
        threading.Thread(target=lifecycle_control, args=(path, args.control_token, stopped), name="pi-lifecycle-control", daemon=True).start()
    thread = threading.Thread(target=export_loop, args=(stopped,), name="pi-export-queue", daemon=True)
    thread.start()
    reclaim_thread = threading.Thread(target=reclaim_loop,
        args=(stopped, reclaim_interval, reclaim_idle_seconds, reclaim_limit), name="pi-reclaim-sweep", daemon=True)
    reclaim_thread.start()
    prewarm_cleanup_thread = threading.Thread(target=prewarm_cleanup_loop,
        args=(stopped, prewarm_cleanup_interval, prewarm_cleanup_idle_seconds, prewarm_cleanup_limit),
        name="pi-prewarm-cleanup-sweep", daemon=True)
    prewarm_cleanup_thread.start()
    try:
        running_ops = {}
        running_prewarms = {}
        def execute_operation(operation):
            from django.db import connections
            try:
                from . import transport
                from .policy import AiError
                def canceled():
                    if stopped.is_set():
                        raise AiError("Pi worker 正在停止", "pi_worker_stopped", 503)
                with transport.request_cancellation(canceled):
                    perform(operation, stopped)
            finally:
                connections.close_all()
        def execute_prewarm_dispatch(dispatch):
            from django.db import connections
            try:
                execute_prewarm(dispatch)
            finally:
                connections.close_all()
        while not stopped.is_set():
            close_old_connections()
            if not ensure_loop_connection(stopped):
                break
            running_ops = {key: value for key, value in running_ops.items() if value.is_alive()}
            running_prewarms = {key: value for key, value in running_prewarms.items() if value.is_alive()}
            from .pi_native import scheduler_tick
            scheduler_tick()
            if len(running_ops) < max_concurrent_ops:
                op = claim()
                if op:
                    worker = threading.Thread(target=execute_operation, args=(op,), name="pi-run-"+op.id, daemon=True)
                    running_ops[op.id] = worker
                    worker.start()
                    continue
            # Task brief item 3: prewarm dispatches are claimed on the same
            # loop pass whenever there is no real queued operation to run
            # first -- a real prompt's own runner:create always takes
            # priority over a backend-initiated prewarm. Registered in the
            # same shutdown join as every op thread, so main()'s own
            # shutdown join (below) waits for an in-flight prewarm create
            # exactly like it already waits for an in-flight operation.
            if len(running_prewarms) < max(2, max_concurrent_ops):
                prewarm = claim_prewarm()
                if prewarm:
                    worker = threading.Thread(target=execute_prewarm_dispatch, args=(prewarm,), name="pi-prewarm-"+prewarm.id, daemon=True)
                    running_prewarms[prewarm.id] = worker
                    worker.start()
                    continue
            stopped.wait(.15)
    except KeyboardInterrupt:
        stopped.set()
    finally:
        stopped.set()
        thread.join(timeout=5)
        reclaim_thread.join(timeout=5)
        prewarm_cleanup_thread.join(timeout=5)
        all_workers = [*running_ops.values(), *running_prewarms.values()]
        for worker in all_workers:
            worker.join(timeout=5)
        if any(worker.is_alive() for worker in all_workers):
            raise SystemExit("Pi worker shutdown is unresolved; no stopped receipt was issued")
        if args.control_file:
            # Receipt contains no model prompt, customer data or channel secret.
            done = Path(str(path)+".stopped")
            with done.open("x", encoding="utf-8") as file:
                file.write(json.dumps({"version": 1, "token": args.control_token, "status": "stopped"}, separators=(",", ":")))


if __name__ == "__main__":
    main()
