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
        "calls": 0, "pricedCalls": 0, "unpricedCalls": 0,
        "inputTokens": 0, "outputTokens": 0, "cachedInputTokens": 0, "costCents": 0,
    })


def _add_usage(bucket, usage):
    if not isinstance(usage, dict):
        return
    bucket["calls"] += 1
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


def summary(principal, days=7):
    current_principal(principal, admin=True)
    days = integer(days, "days", 1, 30)
    cutoff = _window_start(days)
    totals, truncated = {}, False

    chat_rows = list(m.AiChatRequestReceipts.objects
        .filter(status="succeeded", created_at__gte=cutoff, model_id__isnull=False)
        .order_by("-created_at").values("model_id", "result_json")[:ROWS_CAP])
    if len(chat_rows) >= ROWS_CAP:
        truncated = True
    for row in chat_rows:
        try:
            execution = json.loads(row["result_json"] or "{}").get("execution")
        except (ValueError, TypeError):
            execution = None
        if isinstance(execution, dict):
            _add_usage(_bucket(totals, row["model_id"]), execution)

    pi_rows = list(PiDispatch.objects
        .filter(kind="model", status="completed", created_at__gte=cutoff, operation__model_id__gt="")
        .order_by("-created_at").values("operation__model_id", "usage_json")[:ROWS_CAP])
    if len(pi_rows) >= ROWS_CAP:
        truncated = True
    for row in pi_rows:
        try:
            usage = json.loads(row["usage_json"] or "{}")
        except (ValueError, TypeError):
            usage = None
        if isinstance(usage, dict):
            _add_usage(_bucket(totals, row["operation__model_id"]), usage)

    names = {model.id: (model.name or model.model_name) for model in
        m.AiModels.objects.filter(id__in=totals).only("id", "name", "model_name")}
    items = [{
        "modelId": model_id, "modelName": names.get(model_id, model_id),
        "calls": bucket["calls"], "pricedCalls": bucket["pricedCalls"], "unpricedCalls": bucket["unpricedCalls"],
        "inputTokens": bucket["inputTokens"], "outputTokens": bucket["outputTokens"], "cachedInputTokens": bucket["cachedInputTokens"],
        "costCents": bucket["costCents"],
    } for model_id, bucket in totals.items()]
    items.sort(key=lambda item: (-item["costCents"], -item["calls"]))
    return {"days": days, "timezone": "Asia/Shanghai", "truncated": truncated, "rowCap": ROWS_CAP, "items": items}
