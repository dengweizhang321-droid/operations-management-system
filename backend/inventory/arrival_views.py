"""到货核销接口：GET 看汇总、单条和明细；POST 重算、改到货数、恢复自动。"""
from __future__ import annotations

from datetime import date
import re

from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_http_methods

from . import arrivals
from .errors import InventoryApiError
from .revisions import revision_value
from .views import _body, _error, _json, _principal, _replay_write


READ_ROLES = {"viewer", "analyst", "operator", "admin"}
WRITE_ROLES = {"operator", "admin"}
PLAN_ID_RE = re.compile(r"[A-Za-z0-9_\-]{1,128}")
MAX_PLAN_IDS = 50
MAX_REASON = 500

VIEW_PARAMS = {"summary": {"view"}, "plans": {"view", "planIds"}, "detail": {"view", "planId"}, "late": {"view", "date"}}
ACTION_KEYS = {
    "recalculate": ({"scope"}, {"cursor", "limit", "start"}),
    "set_received": ({"planId", "receivedQuantity", "throughDate", "reason", "expectedReceived"}, set()),
    "clear_override": ({"planId", "reason", "expectedReceived"}, set()),
}


def _plan_id(value: object) -> str:
    if not isinstance(value, str) or not PLAN_ID_RE.fullmatch(value):
        raise InventoryApiError("planId 无效")
    return value


def _integer(value: object, label: str, *, nullable: bool = False) -> int | None:
    if value is None and nullable:
        return None
    if type(value) is not int or not 0 <= value <= 10_000_000:
        raise InventoryApiError(f"{label} 必须是非负整数")
    return value


def _optional_date(value: object, label: str = "throughDate") -> date | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise InventoryApiError(f"{label} 必须是 YYYY-MM-DD 日期")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise InventoryApiError(f"{label} 必须是 YYYY-MM-DD 日期") from error


def _reason(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value.strip()) > MAX_REASON:
        raise InventoryApiError(f"reason 不能超过 {MAX_REASON} 字")
    return value.strip()


def _read(request: HttpRequest) -> dict[str, object]:
    view = request.GET.get("view", "")
    if view not in VIEW_PARAMS or set(request.GET) != VIEW_PARAMS[view]:
        raise InventoryApiError("到货核销查询参数无效")
    if view == "summary":
        return arrivals.summary()
    if view == "late":
        day = _optional_date(request.GET.get("date"), "date")
        if day is None:
            raise InventoryApiError("date 必须是 YYYY-MM-DD 日期")
        return arrivals.late(day)
    if view == "detail":
        return arrivals.detail(_plan_id(request.GET.get("planId")))
    ids = [_plan_id(value) for value in request.GET.get("planIds", "").split(",") if value]
    if not 1 <= len(ids) <= MAX_PLAN_IDS:
        raise InventoryApiError(f"planIds 必须是 1 到 {MAX_PLAN_IDS} 个计划")
    return arrivals.plans_view(list(dict.fromkeys(ids)))


def _write(principal, body: dict[str, object]) -> dict[str, object]:
    action = body.get("action")
    if action not in ACTION_KEYS:
        raise InventoryApiError("到货核销操作无效")
    required, optional = ACTION_KEYS[action]
    keys = set(body) - {"action"}
    if required - keys or keys - required - optional:
        raise InventoryApiError("到货核销请求字段无效")
    if action == "recalculate":
        scope, cursor = body["scope"], body.get("cursor") or ""
        limit, start = body.get("limit", arrivals.DEFAULT_LIMIT), body.get("start", False)
        if scope not in {"all", "changed"} or not isinstance(cursor, str) or len(cursor) > 512:
            raise InventoryApiError("scope 或 cursor 无效")
        if type(limit) is not int or not 1 <= limit <= arrivals.MAX_LIMIT or not isinstance(start, bool):
            raise InventoryApiError("limit 或 start 无效")
        return arrivals.recalculate(principal, scope, cursor, limit, start)
    plan_id = _plan_id(body["planId"])
    expected = _integer(body["expectedReceived"], "expectedReceived", nullable=True)
    reason = _reason(body.get("reason"))
    if action == "clear_override":
        return arrivals.clear_override(principal, plan_id, reason, expected)
    received = _integer(body["receivedQuantity"], "receivedQuantity")
    through = _optional_date(body.get("throughDate"))
    return arrivals.set_received(principal, plan_id, received, through, reason, expected)


@require_http_methods(["GET", "POST"])
def endpoint(request: HttpRequest) -> JsonResponse:
    try:
        if request.method == "GET":
            _principal(request, READ_ROLES)
            return _json(_read(request), revision=revision_value())
        principal = _principal(request, WRITE_ROLES)
        body = _body(request)
        return _replay_write(request, principal, lambda: (_write(principal, body), 200))
    except Exception as error:
        return _error(error, "到货核销处理失败")
