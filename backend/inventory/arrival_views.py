"""到货核销接口：清理清单与明细（读）、批量结单 / 重算 / 人工改数（写）。"""
from __future__ import annotations

import logging
import re

from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_http_methods

from . import arrivals
from .errors import InventoryApiError
from .plans import update_plan
from .views import _body, _consistent_read, _error, _json, _one, _principal, _replay_write, _unknown


logger = logging.getLogger(__name__)
PLAN_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
BATCH_LIMIT = 100  # 网关默认 30 秒超时；页面按这个数分批发
MAX_QUANTITY = 10_000_000


def _plan_id(value: object) -> str:
    if not isinstance(value, str) or not PLAN_ID_RE.fullmatch(value):
        raise InventoryApiError("备货计划标识无效")
    return value


def _quantity(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_QUANTITY:
        raise InventoryApiError("到货数量必须是 0 到 10,000,000 之间的整数")
    return value


def _note(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 500:
        raise InventoryApiError("备注无效")
    return value.strip()


def _close_items(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= BATCH_LIMIT:
        raise InventoryApiError(f"单次必须处理 1 到 {BATCH_LIMIT} 条备货计划")
    items: list[dict[str, object]] = []
    seen: set[str] = set()
    for value in raw:
        if not isinstance(value, dict) or set(value) - {"id", "outcome", "receivedQuantity", "note"}:
            raise InventoryApiError("批量处理请求无效")
        plan_id = _plan_id(value.get("id"))
        outcome = value.get("outcome")
        if outcome not in {"complete", "cancel"} or plan_id in seen:
            raise InventoryApiError("批量处理请求无效")
        quantity = value.get("receivedQuantity")
        if quantity is not None:
            if outcome != "complete":
                raise InventoryApiError("只有完成计划时可以指定到货数")
            quantity = _quantity(quantity)
        seen.add(plan_id)
        items.append({"id": plan_id, "outcome": outcome, "quantity": quantity, "note": _note(value.get("note"))})
    return items


def close_plans(items: list[dict[str, object]], actor_email: str) -> list[dict[str, object]]:
    """逐条处理、逐条返回结果；一条失败不影响其他条。

    先做会腾出到货的（取消、到货记 0），其余计划按腾出后的分摊结果定数。
    """
    ordered = sorted(items, key=lambda item: not (item["outcome"] == "cancel" or item["quantity"] == 0))
    results: dict[str, dict[str, object]] = {}
    for item in ordered:
        plan_id = str(item["id"])
        status = "completed" if item["outcome"] == "complete" else "cancelled"
        try:
            plan = update_plan(
                plan_id, status, None, actor_email=actor_email,
                arrival_quantity=item["quantity"], arrival_note=str(item["note"]),
            )
            if plan is None:
                results[plan_id] = {"id": plan_id, "ok": False, "error": "备货计划不存在"}
                continue
            results[plan_id] = {
                "id": plan_id, "ok": True, "status": status,
                "receivedQuantity": arrivals.received_quantity(plan_id),
            }
        except InventoryApiError as error:
            results[plan_id] = {"id": plan_id, "ok": False, "error": str(error)}
        except Exception:
            logger.exception("Arrival batch close failed")
            results[plan_id] = {"id": plan_id, "ok": False, "error": "处理失败，请刷新后重试"}
    return [results[str(item["id"])] for item in items]


@require_http_methods(["GET", "POST", "PATCH"])
def endpoint(request: HttpRequest) -> JsonResponse:
    try:
        if request.method == "GET":
            _principal(request, {"viewer", "analyst", "operator", "admin"})
            _unknown(request, {"view", "planId"}, "到货核销查询")
            view, plan_id = _one(request, "view"), _one(request, "planId")
            if plan_id is not None and view is None:
                identifier = _plan_id(plan_id)
                payload, revision = _consistent_read(lambda: arrivals.plan_detail(identifier))
            elif view == "cleanup" and plan_id is None:
                payload, revision = _consistent_read(arrivals.cleanup_list)
            else:
                raise InventoryApiError("到货核销查询须指定 view=cleanup 或 planId")
            return _json(payload, revision=revision)
        principal = _principal(request, {"operator", "admin"})
        body = _body(request)
        if request.method == "PATCH":
            if set(body) - {"id", "receivedQuantity", "note"}:
                raise InventoryApiError("改到货数请求无效")
            plan_id = _plan_id(body.get("id"))
            quantity = _quantity(body.get("receivedQuantity"))
            note = _note(body.get("note"))

            def change() -> tuple[dict[str, object], int]:
                arrival = arrivals.set_received_quantity(plan_id, quantity, principal.email, note)
                return {"ok": True, "planId": plan_id, "arrival": arrival}, 200

            return _replay_write(request, principal, change)
        action = body.get("action")
        if action == "close" and set(body) == {"action", "items"}:
            items = _close_items(body["items"])

            def close() -> tuple[dict[str, object], int]:
                results = close_plans(items, principal.email)
                failed = sum(not item["ok"] for item in results)
                return {"ok": failed == 0, "results": results, "succeeded": len(results) - failed,
                        "failed": failed}, 200

            return _replay_write(request, principal, close)
        if action == "recalculate" and not set(body) - {"action", "cursor", "limit"}:
            cursor = body.get("cursor") or ""
            limit = body.get("limit", arrivals.RECALCULATE_CHUNK)
            if not isinstance(cursor, str) or len(cursor) > 512 or isinstance(limit, bool) \
                    or not isinstance(limit, int) or not 1 <= limit <= 100:
                raise InventoryApiError("重算请求无效")

            def recalculate() -> tuple[dict[str, object], int]:
                return {"ok": True, **arrivals.recalculate_page(cursor, limit)}, 200

            return _replay_write(request, principal, recalculate)
        raise InventoryApiError("到货核销请求无效")
    except Exception as error:
        return _error(error, "到货核销处理失败")
