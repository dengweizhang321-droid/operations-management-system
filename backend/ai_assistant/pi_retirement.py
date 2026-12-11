"""Read-only retirement of Pi sessions whose execution host no longer exists.

The Windows WSL Runner was retired when the system moved to macOS. Its
containers and named volumes never reached the new Lima Runner, so those
sessions can never run again -- but their history (events) and collected
files are ordinary PostgreSQL rows and remain worth reading.

A retired session is stored as status="frozen" plus one
`environment_retired` PiEvent marker. "frozen" keeps every existing write and
worker path closed exactly as before (prompt, upload, workspace, business
actions, reclaim/prewarm sweeps all already refuse or skip it). The marker
only re-opens the four read paths (listing title, detail, events, file
download), and only for the original owner whose role and scope still cover
the session -- the same predicate get_session() uses; anything else keeps
the ordinary frozen (hidden) behavior.

Retirement never talks to a Runner, never queues a dispose (there is nothing
left to dispose on the new host), never rewrites an operation's status
(an unknown outcome stays unknown), and never deletes a row.
"""
from django.utils import timezone

from .pi_models import PiEvent, PiOperation, PiSession
from .policy import AiError, identifier, mutation, scope_covers

RETIRED_EVENT = "environment_retired"
RETIRED_REASON = "host_retired"
LIVE_OPERATION_STATUSES = {"queued", "running", "canceling"}


def retired_session_ids(session_ids):
    ids = list(session_ids)
    if not ids:
        return set()
    return set(PiEvent.objects.filter(session_id__in=ids, event_type=RETIRED_EVENT).values_list("session_id", flat=True))


def is_retired(session):
    return session.status == "frozen" and PiEvent.objects.filter(session=session, event_type=RETIRED_EVENT).exists()


def viewable(session, principal, *, retired=None):
    """True only for a retired session the principal could still open unfrozen."""
    if session.status != "frozen":
        return False
    if retired is None:
        retired = is_retired(session)
    return bool(retired and session.owner_email == principal.email.lower()
                and session.actor_role == principal.role and scope_covers(principal.scope, session.scope_json))


def refuse_if_retired(session):
    if is_retired(session):
        raise AiError("原执行主机已退役，本会话只能查看历史", "pi_environment_retired", 409)


# Business-action commands that only settle or withdraw an existing action and
# never start new work; they stay available so unknown business effects can
# still be reconciled after retirement. "confirm" (would execute) is refused.
SETTLING_BUSINESS_COMMANDS = {"cancel", "reconcile"}


def refuse_write(session_id, principal, *, name=None, payload=None):
    """Central guard for every POST/PATCH under pi/sessions/<id>/..."""
    from . import pi_service as service
    if name == "business-actions" and isinstance(payload, dict) and payload.get("command") in SETTLING_BUSINESS_COMMANDS:
        return
    refuse_if_retired(service.get_session(session_id, principal))


def candidates(created_before):
    """Sessions created before the cutover that are not yet retired."""
    retired = PiEvent.objects.filter(event_type=RETIRED_EVENT).values_list("session_id", flat=True)
    return PiSession.objects.filter(created_at__lt=created_before).exclude(id__in=retired).order_by("created_at", "id")


def observation(created_before):
    rows = list(candidates(created_before))
    by_status = {}
    for row in rows:
        by_status[row.status] = by_status.get(row.status, 0) + 1
    live = [row.id for row in rows if PiOperation.objects.filter(session=row, status__in=LIVE_OPERATION_STATUSES).exists()]
    return {"createdBefore": created_before.isoformat(), "candidateCount": len(rows), "byStatus": by_status,
            "alreadyRetiredCount": PiEvent.objects.filter(event_type=RETIRED_EVENT).count(),
            "blockedByLiveOperation": live,
            "sessions": [{"id": row.id, "status": row.status, "createdAt": row.created_at.isoformat(),
                          "activeOperationId": row.active_operation_id} for row in rows]}


def retire(created_before, *, request_id, confirm_count, host):
    """Retire every candidate in one all-or-nothing transaction.

    confirm_count must equal the observed candidate count, so a set that
    changed between observation and apply is refused rather than widened.
    """
    identifier(request_id, "requestId")
    identifier(host, "host")
    if created_before > timezone.now():
        raise AiError("截止时间不能晚于当前时间", "invalid_request", 400)
    from . import pi_service as service
    with mutation():
        rows = list(candidates(created_before).select_for_update())
        if len(rows) != confirm_count:
            raise AiError(f"候选会话数为 {len(rows)}，与确认数 {confirm_count} 不一致，未做任何修改",
                          "pi_retire_count_mismatch", 409)
        live = [row.id for row in rows if PiOperation.objects.filter(session=row, status__in=LIVE_OPERATION_STATUSES).exists()]
        if live:
            raise AiError("存在仍在排队或执行中的操作，请先停止 Pi worker 并核实", "pi_retire_live_operation", 409)
        for row in rows:
            previous = row.status
            if row.status != "frozen":
                row.status = "frozen"
                row.save(update_fields=["status"])
            service.event(row, RETIRED_EVENT, {"reason": RETIRED_REASON, "host": host, "requestId": request_id,
                                               "previousStatus": previous})
    return {"retired": len(rows), "requestId": request_id, "host": host, "createdBefore": created_before.isoformat()}
