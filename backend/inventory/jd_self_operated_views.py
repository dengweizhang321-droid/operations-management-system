from django.conf import settings
from django.views.decorators.http import require_http_methods

from . import jd_self_operated as service
from .errors import InventoryApiError
from .jd_logistics import _text
from .jd_logistics_views import _consistent_read
from .views import _body, _error, _json, _one, _positive, _principal, _replay_write, _unknown

TEXT_FILTERS = {
    "departmentId": 80, "shopName": 200, "warehouseName": 200, "category": 160,
    "networkType": 40, "q": 100, "goodsCode": 160, "batchId": 64, "view": 16,
    "sort": 16, "healthState": 32,
    "orderStatus": 80, "dcName": 160, "diffOnly": 10,
    "rootType": 120, "settlementState": 80, "confirmStatus": 80, "verifyStatus": 80,
    "billType": 80, "feeType": 160, "billNo": 120, "poNo": 120,
}
MAX_BODY_BYTES = 32 * 1024 * 1024


@require_http_methods(["GET", "POST", "PATCH"])
def endpoint(request):
    try:
        if request.method == "GET":
            if settings.DJANGO_PROCESS_ROLE not in {"inventory_reader", "development"}:
                raise InventoryApiError("当前进程不是库存读取服务", code="inventory_reader_process_required", status=503)
            _principal(request, {"viewer", "analyst", "operator", "admin"})
            _unknown(request, {"operation", "page", "pageSize", *TEXT_FILTERS}, "京东自营入仓")
            filters = {}
            for key, maximum in TEXT_FILTERS.items():
                value = _one(request, key)
                if value:
                    filters[key] = _text(value, key, maximum)
            filters["page"] = _positive(_one(request, "page"), 1, "page", 10000)
            filters["pageSize"] = _positive(_one(request, "pageSize"), 25, "pageSize", 100)
            operation = _one(request, "operation") or "monitor"
            payload, revision = _consistent_read(lambda: service.read(operation, filters))
            return _json({"success": True, "data": payload}, revision=revision)
        principal = _principal(request, {"admin"})
        _unknown(request, set(), "京东自营入仓写入")
        if len(request.body) > MAX_BODY_BYTES:
            raise InventoryApiError("导入请求过大", code="payload_too_large", status=413)
        payload = _body(request)
        if request.method == "POST":
            if payload.get("operation") not in {
                "import",
                "import_purchase_orders",
                "import_reconciliation",
                "import_logistics_bills",
                "import_product_master",
            }:
                raise InventoryApiError("写入操作无效")
            action = service.import_payload
        else:
            if payload.get("operation") != "settings":
                raise InventoryApiError("写入操作无效")
            action = service.update_settings
        return _replay_write(request, principal, lambda: ({"success": True, "data": action(payload, principal.email)}, 200))
    except Exception as error:
        return _error(error, "京东自营入仓处理失败")
