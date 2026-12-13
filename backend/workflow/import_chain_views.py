from django.views.decorators.http import require_http_methods

from .errors import WorkflowApiError
from .import_chain_status import read_today_status
from .import_chain_success import read_success_rates
from .revisions import revision_value
from .views import _error, _json, _principal


@require_http_methods(["GET"])
def today_status(request):
    try:
        _principal(request, {"viewer", "analyst", "operator", "admin"})
        if request.GET:
            raise WorkflowApiError("此接口仅查询北京时间当前日期，不接受筛选参数。")
        payload = read_today_status()
        # Workflow revision authenticates the existing gateway contract only;
        # checkedAt identifies this independent n8n read snapshot. No caching.
        return _json(payload, revision=revision_value())
    except Exception as error:
        return _error(error, "读取 n8n 今日状态失败。")


@require_http_methods(["GET"])
def success_rates(request):
    try:
        _principal(request, {"viewer", "analyst", "operator", "admin"})
        if request.GET:
            raise WorkflowApiError("此接口固定统计最近 30 天，不接受筛选参数。")
        return _json(read_success_rates(), revision=revision_value())
    except Exception as error:
        return _error(error, "读取最近 30 天成功率失败。")
