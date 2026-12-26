"""每周推广建议接口（只读）。

成本权限在这里先判断，没有权限直接 403，之后才读财报、库存和推广数据；响应里不带店名、保本线和
条数。页面打开时先问 ``access``，它只看身份和配置。
"""
from __future__ import annotations

from datetime import date

from django.utils import timezone
from django.views.decorators.http import require_GET

from . import jzt_advice
from .errors import WorkflowApiError
from .revisions import revision_value
from .views import _error, _json, _principal

READ_ROLES = {"viewer", "analyst", "operator", "admin"}


def _invalid(message: str) -> WorkflowApiError:
    return WorkflowApiError(message, code="invalid_request", status=400)


def _failed(error: Exception):
    if isinstance(error, jzt_advice.AdviceConfigError):
        return _json({"error": str(error), "code": "config_invalid"}, 503)
    return _error(error, "推广建议读取失败")


@require_GET
def advice(request):
    try:
        principal = _principal(request, READ_ROLES, unrestricted=False)
        if not jzt_advice.can_view(principal):
            raise WorkflowApiError("没有成本查看权限", code="cost_access_denied", status=403)
        if set(request.GET) - {"asOf", "shopName"}:
            raise _invalid("查询条件无效")
        names = [value.strip() for value in request.GET.getlist("shopName")]
        configured = {shop["shopName"] for shop in jzt_advice.load_config()["shops"]}
        if any(name not in configured for name in names):
            raise _invalid("这家店没有推广建议")
        try:
            as_of = date.fromisoformat(request.GET["asOf"]) if "asOf" in request.GET else timezone.localdate()
        except ValueError as error:
            raise _invalid("asOf 无效") from error
        result = jzt_advice.advise(names, as_of, principal)
        return _json(result, revision=revision_value())
    except Exception as error:
        return _failed(error)


@require_GET
def access(request):
    try:
        principal = _principal(request, READ_ROLES, unrestricted=False)
        if request.GET:
            raise _invalid("查询条件无效")
        return _json(jzt_advice.access(principal), revision=revision_value())
    except Exception as error:
        return _failed(error)
