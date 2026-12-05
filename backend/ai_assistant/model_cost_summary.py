"""B2: read-only last-7-days cost-by-model rollup for AI admin.

Chat usage/cost lives inside AiChatRequestReceipts.result_json (set at the
same time as the succeeded status, see chat.py's "row.result_json =
canonical(result)"), and Pi usage/cost lives inside PiDispatch.usage_json
(set in pi_gateway.execute()). Neither is a SQL-summable column -- both are
free-form JSON text -- so this aggregates in Python over a row cap, the same
bounded-read approach _agents_usage() (pi_native.py) already uses for a
single session's subagents.
"""
import json
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from django.db.models import JSONField
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import Cast
from django.utils import timezone
from . import models as m
from .pi_models import PiDispatch
from .policy import current_principal, integer

ROWS_CAP = 20000
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _window_start(days):
    # Asia/Shanghai midnight, `days` calendar days ago -- not a rolling
    # 24h*N window measured from the current instant.
    local_today = timezone.now().astimezone(SHANGHAI).date()
    local_midnight = local_today - timedelta(days=days - 1)
    return datetime.combine(local_midnight, time(), tzinfo=SHANGHAI)


def _bucket(totals, model_id):
    return totals.setdefault(model_id, {
        "chatTurns": 0, "piDispatches": 0, "pricedCalls": 0, "unpricedCalls": 0,
        "inputTokens": 0, "outputTokens": 0, "cachedInputTokens": 0, "costCents": 0,
    })


def _add_usage(bucket, usage, *, kind):
    if not isinstance(usage, dict):
        return
    bucket["chatTurns" if kind == "chat" else "piDispatches"] += 1
    cost = usage.get("costCents")
    if type(cost) is int:
        bucket["pricedCalls"] += 1
        bucket["costCents"] += cost
    else:
        bucket["unpricedCalls"] += 1
    for key in ("inputTokens", "outputTokens", "cachedInputTokens"):
        value = usage.get(key)
        if type(value) is int and value >= 0:
            bucket[key] += value


def _chat_executions(cutoff):
    """(model_id, execution dict) pairs for every succeeded receipt since cutoff.

    result_json is a TextField holding the whole receipt, including the
    full model reply text (chat.py's "row.result_json = canonical(result)")
    -- up to MAX_REPLY_CHARACTERS (524288) characters per row. Pulling that
    whole column for ROWS_CAP rows would be a severe memory spike for a
    read-only admin summary that only needs the small "execution" sub-object.

    Cast(..., JSONField()) + KeyTransform("execution", ...) extracts just
    that sub-object server-side on both backends this project runs on:
    PostgreSQL compiles it to the native ->/->>  JSONB operators (no full
    value transferred); SQLite's json1 extension (bundled since 3.9, and
    Django's own JSONField support requires it) compiles it to
    JSON_EXTRACT(...), used the same way here as Django's existing
    Cast(field, JSONField()) pattern in policy.py's scope_filter(). Neither
    transfers the untouched "reply" text back to Python.

    Defensive fallback: chat.py only ever writes result_json as
    canonical(result) in the same save() that sets status="succeeded"
    (there is no other write site for a succeeded row), so in practice this
    column is always NULL or valid JSON for rows this query selects. But an
    invalid-JSON TextField value is a hard database error on the cast on
    both backends (SQLite: "malformed JSON"; PostgreSQL: "invalid input
    syntax for type json") -- unlike the old row-by-row json.loads(), which
    degraded a single bad row to "no execution found" instead of failing
    the whole page. Catch that query-level failure and fall back to the
    slower, still-bounded, still-chunked row-by-row path rather than
    returning a 500 to the admin page over one corrupt historical row.
    """
    base = (m.AiChatRequestReceipts.objects
        .filter(status="succeeded", created_at__gte=cutoff, model_id__isnull=False)
        .order_by("-created_at"))
    try:
        rows = (base.annotate(_rj=Cast("result_json", JSONField()))
                    .annotate(execution=KeyTransform("execution", "_rj"))
                    .values("model_id", "execution")[:ROWS_CAP])
        pairs = [(row["model_id"], row["execution"]) for row in rows.iterator(chunk_size=500)]
    except Exception:
        pairs = []
        for row in base.values("model_id", "result_json")[:ROWS_CAP].iterator(chunk_size=500):
            try:
                execution = json.loads(row["result_json"] or "{}").get("execution")
            except (ValueError, TypeError):
                execution = None
            pairs.append((row["model_id"], execution))
    return pairs


def summary(principal, days=7):
    current_principal(principal, admin=True)
    days = integer(days, "days", 1, 30)
    cutoff = _window_start(days)
    totals, truncated = {}, False

    chat_pairs = _chat_executions(cutoff)
    if len(chat_pairs) >= ROWS_CAP:
        truncated = True
    for model_id, execution in chat_pairs:
        if isinstance(execution, dict):
            _add_usage(_bucket(totals, model_id), execution, kind="chat")

    pi_query = (PiDispatch.objects
        .filter(kind="model", status="completed", created_at__gte=cutoff, operation__model_id__gt="")
        .order_by("-created_at").values("operation__model_id", "usage_json")[:ROWS_CAP])
    pi_row_count = 0
    for row in pi_query.iterator(chunk_size=500):
        pi_row_count += 1
        try:
            usage = json.loads(row["usage_json"] or "{}")
        except (ValueError, TypeError):
            usage = None
        if isinstance(usage, dict):
            _add_usage(_bucket(totals, row["operation__model_id"]), usage, kind="pi")
    if pi_row_count >= ROWS_CAP:
        truncated = True

    names = {model.id: (model.name or model.model_name) for model in
        m.AiModels.objects.filter(id__in=totals).only("id", "name", "model_name")}
    items = [{
        "modelId": model_id, "modelName": names.get(model_id, model_id),
        "chatTurns": bucket["chatTurns"], "piDispatches": bucket["piDispatches"],
        "pricedCalls": bucket["pricedCalls"], "unpricedCalls": bucket["unpricedCalls"],
        "inputTokens": bucket["inputTokens"], "outputTokens": bucket["outputTokens"], "cachedInputTokens": bucket["cachedInputTokens"],
        "costCents": bucket["costCents"],
    } for model_id, bucket in totals.items()]
    items.sort(key=lambda item: (-item["costCents"], -(item["chatTurns"] + item["piDispatches"])))
    return {
        "days": days, "timezone": "Asia/Shanghai", "truncated": truncated, "rowCap": ROWS_CAP,
        # B2 review point 4: the page must state its scope explicitly --
        # only successfully completed turns/dispatches are counted; a
        # stopped or errored round never reaches status="succeeded" /
        # "completed" and so never enters this aggregation at all.
        "scope": {
            "onlySucceededCalls": True,
            "chatUnit": "turn",  # One row of AiChatRequestReceipts, i.e. one whole multi-round Chat answer() call.
            "piUnit": "dispatch",  # One row of PiDispatch(kind="model"), i.e. one single model round-trip.
        },
        "items": items,
    }
