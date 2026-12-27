"""Single-store read-only composition of the owning product/promotion readers.

No platform, advertising or ERP metric is recomputed here. Each owning envelope
retains its own scope, dimension, coverage and token. One outer read deadline
covers all sources and final actor/revision checks.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import re
import time

from django.db import DatabaseError, close_old_connections, connection, transaction
from django.db.models import Exists, OuterRef
from django.http import QueryDict

from .errors import NetshopApiError
from .insights_common import actor_fence, context_versions, read_context, validate_context
from .models import NetshopImportBatch, NetshopRow
from .query import _canonical_token, positive, revision_value
from .read_cache import cached_netshop_read, can_use_cache
from . import product_insights, promotion_insights
from .product_scope_series import read_product_scope_series
from .panorama_workflow_client import read_panorama_workflow, verify_panorama_workflow
from .panorama_sales_client import resolve_panorama_sales, read_panorama_sales, verify_panorama_sales
from .panorama_finance_client import read_panorama_finance, verify_panorama_finance
from sales.netshop_period_series import restore_period_point

SCHEMA_VERSION = "netshop-store-panorama-v1"
READER_SECONDS = 65
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
SECTION_KEYS = (
    "performance", "traffic", "products", "promotion", "margin", "customers", "targets", "dataQuality",
)
SHARED_PARAMS = {"platform", "outlet", "dimension", "startDate", "endDate", "periodKind", "snapshotToken"}
TABLE_PARAMS = {"q", "page", "pageSize", "section", "sectionToken", "grain", "purePlatform"}
SECTION_SOURCES = {
    "performance": ["products", "productSeries", "sales", "promotion"], "traffic": ["products", "productSeries"], "products": ["products"],
    "promotion": ["promotion"], "margin": ["sales"], "customers": ["products"], "targets": ["finance", "workflow"],
    "dataQuality": ["products", "productSeries", "promotion", "sales", "finance", "workflow"],
}
CAPABILITY_IDS = {
    "performance": ["platform_payment", "platform_quantity", "erp_net_sales", "orders", "order_average_value", "order_margin", "large_margin_rate", "platform_refund", "product_changes", "platform_trend", "platform_day_detail", "erp_trend", "erp_detail"],
    "traffic": ["page_views", "visitors", "customers", "conversion", "visitor_value", "favorites", "add_cart_customers", "add_cart_quantity", "order_customers", "order_quantity", "order_payment", "transaction_orders", "search_impressions", "search_clicks", "search_click_rate", "search_visitors", "search_customers", "stay_time", "bounce_rate", "traffic_trend"],
    "products": ["traded_products", "category_contribution", "top_concentration", "growth_decline", "product_detail", "inventory"],
    "promotion": ["spend", "attributed_payment", "roas", "cpc", "spend_rate", "trend", "distribution", "promotion_detail"],
    "margin": ["cost", "order_margin", "large_margin", "large_margin_rate", "return_amount", "return_quantity", "contribution"],
    "customers": ["new_old_buyers", "b2b_payment", "b2b_orders", "b2b_quantity", "b2b_product_structure", "unique_customers", "repeat_purchase", "b2b_share"],
    "targets": ["annual_target", "finance_month", "history", "events"],
    "dataQuality": ["coverage", "field_availability", "source_freshness", "mapping", "comparability", "import_records"],
}


def _budget(deadline):
    if time.monotonic() >= deadline:
        raise NetshopApiError("店铺全景读取超出65秒整体预算，请缩小日期范围", code="source_not_ready", status=503)


def _validate(params: QueryDict):
    if set(params) - SHARED_PARAMS - TABLE_PARAMS or any(len(params.getlist(k)) != 1 for k in params):
        raise NetshopApiError("店铺全景请求包含未知或重复参数")
    shared = QueryDict("", mutable=True)
    for key in SHARED_PARAMS:
        if key in params:
            shared.setlist(key, params.getlist(key))
    spec = validate_context(shared)
    if len(spec["platforms"]) != 1 or len(spec["outlets"]) != 1:
        raise NetshopApiError("店铺全景须显式选择唯一平台和精确店铺")
    query = params.get("q", "")
    if len(query) > 120 or any(ord(c) < 32 or ord(c) == 127 for c in query):
        raise NetshopApiError("商品搜索最多120字符且不能含控制字符")
    section = params.get("section", "performance")
    if section not in SECTION_KEYS:
        raise NetshopApiError("店铺全景章节无效")
    grain = params.get("grain", "day")
    if grain not in {"day", "week", "month"}:
        raise NetshopApiError("店铺全景趋势粒度无效")
    if params.get("purePlatform", "0") not in {"0", "1"}:
        raise NetshopApiError("店铺全景纯平台模式参数无效")
    for key in ("page", "pageSize"):
        if key in params and not re.fullmatch(r"[1-9]\d*", params[key]):
            raise NetshopApiError("店铺全景分页须无前导零的正整数")
    token = params.get("sectionToken")
    if token is not None and not re.fullmatch(r"[a-f0-9]{64}", token):
        raise NetshopApiError("店铺全景sectionToken无效")
    return spec, {
        "q": query.strip(), "page": positive(params.get("page"), 1, "page", 10000),
        "pageSize": positive(params.get("pageSize"), 5, "pageSize", 100), "section": section, "grain": grain,
    }, token


def _sql_fence(deadline):
    def fence(execute, sql, params, many, context):
        statement = re.sub(r"\A(?:\s+|/\*[\s\S]*?\*/|--[^\n]*(?:\n|$))*", "", str(sql))
        read = re.match(r"(?:SELECT|WITH|SHOW|EXPLAIN)\b", statement, re.I) is not None
        if read:
            _budget(deadline)
        result = execute(sql, params, many, context)
        if read:
            _budget(deadline)
        return result
    return fence


def _context_vector(context, deadline):
    _budget(deadline)
    revision = revision_value()
    vector = [{"domain": "netshop", "kind": "owning_revision", "scopeKey": context["scopeKey"], "revision": revision}]
    for platform in context["effectiveScope"]["platforms"]:
        names = [k.split("\x1f", 1)[1] for k in context["effectiveScope"]["shopKeys"] if k.startswith(platform + "\x1f")]
        vector.extend(
            {"domain": "netshop", "kind": platform + ":" + kind, "scopeKey": context["scopeKey"], "revision": value}
            for kind, value in sorted(context_versions(platform, names, revision).items()) if kind != "netshop"
        )
    _budget(deadline)
    if vector != context["sourceRevisions"]:
        raise NetshopApiError("全景参与来源版本已变化，请重新读取", code="insights_revision_changed", status=409)
    return vector


def _joined_vector(contexts):
    revisions = {}
    owning = {}
    for context in contexts:
        for item in context["sourceRevisions"]:
            key = (item["domain"], item["kind"], item["scopeKey"])
            if key in revisions and revisions[key]["revision"] != item["revision"]:
                raise NetshopApiError("全景来源向量不一致", code="insights_revision_changed", status=409)
            if item["kind"] == "owning_revision":
                if item["domain"] in owning and owning[item["domain"]] != item["revision"]:
                    raise NetshopApiError("全景拥有方来源版本不一致", code="insights_revision_changed", status=409)
                owning[item["domain"]] = item["revision"]
            revisions[key] = item
    return [revisions[key] for key in sorted(revisions)]


def _assert_context(source_context, context, *, dimension):
    left, right = source_context["effectiveScope"], context["effectiveScope"]
    if (left["platforms"] != right["platforms"] or left["shopKeys"] != right["shopKeys"]
            or left["dimension"] != dimension or left["periodKind"] != right["periodKind"]
            or source_context["periods"] != context["periods"]):
        raise NetshopApiError("全景来源返回错误店铺或日期范围", code="insights_revision_changed", status=409)


def _products_query(params, table):
    query = QueryDict("", mutable=True)
    for key in SHARED_PARAMS:
        if key in params:
            query.setlist(key, params.getlist(key))
    query.update({"q": table["q"], "page": str(table["page"]), "pageSize": str(table["pageSize"]), "sort": "payment_desc"})
    return product_insights.validate_product_query(query)


def _promotion_query(params, platform, grain):
    query = QueryDict("", mutable=True)
    for key in SHARED_PARAMS - {"snapshotToken", "dimension"}:
        if key in params:
            query.setlist(key, params.getlist(key))
    query.update({"dimension": "sku" if platform == "京东" else "spu", "q": "", "page": "1", "pageSize": "5", "objectKind": "product", "sort": "spend_desc", "trendGrain": grain})
    return query


def _read_products(principal, spec, deadline):
    # Public owning entry keeps its own fences while sharing the S deadline.
    return product_insights.read_product_insights(principal, spec, deadline=deadline)


def _read_promotion(principal, params, deadline):
    return promotion_insights.read_promotion_insights(principal, params, deadline=deadline)


def _read_series(principal, params, grain, deadline):
    query = QueryDict("", mutable=True)
    for key in SHARED_PARAMS:
        if key in params:
            query.setlist(key, params.getlist(key))
    query["grain"] = grain
    return read_product_scope_series(principal, query, deadline=deadline)


def _workflow_scope(context):
    platform, shop = context["effectiveScope"]["shopKeys"][0].split("\x1f", 1)
    window = context["periods"]["current"]
    return {"platform": platform, "shopName": shop, "startDate": window["startDate"], "endDate": window["endDate"]}


def _sales_source(principal, context, deadline, grain):
    if resolve_panorama_sales(context) is None:
        return {"state": "unavailable", "data": None, "reasonCode": "unverified_source", "message": "该店尚无已核验的ERP原始店铺和明确渠道映射，不猜店或读取全域"}
    if context["periods"]["previous"]["days"] > 366:
        return {"state": "unavailable", "data": None, "reasonCode": "not_applicable", "message": "ERP实际基期超过所属366日上限，不截日或缩到最新记录"}
    return _read_source(lambda: read_panorama_sales(principal, context, deadline=deadline, grain=grain), deadline)


def _finance_source(principal, context, deadline):
    if principal.scope is not None:
        return {"state": "unavailable", "data": None, "reasonCode": "not_applicable", "message": "原财报与年度目标仅支持未受限数据范围账号，保留已授权独立章节、不扩大权限"}
    return _read_source(lambda: read_panorama_finance(principal, context, deadline=deadline), deadline)


def _read_source(loader, deadline):
    _budget(deadline)
    try:
        # A failed primary SQL must not poison the next independent source.
        # PostgreSQL rolls this source frame/savepoint back before either
        # service-error branch below runs. Existing reader permissions stay.
        with transaction.atomic():
            data = loader()
    except NetshopApiError as error:
        if error.status != 503:
            raise
        _budget(deadline)
        return {"state": "error", "data": None, "code": "service_unavailable", "message": "所属只读来源暂时不可用；其他已核验章节仍可查看"}
    except DatabaseError:
        _budget(deadline)
        return {"state": "error", "data": None, "code": "service_unavailable", "message": "所属只读来源暂时不可用；其他已核验章节仍可查看"}
    _budget(deadline)
    return {"state": "ready", "data": data}


def _pending(message):
    return {"state": "unavailable", "data": None, "reasonCode": "dependency_pending", "message": message}


def _encode_response(payload):
    return json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")


def _series_capability(identifier, series):
    columns = {column["key"]: index for index, column in enumerate(series["columnDefinitions"])}
    selected = [columns["payment"]] if identifier == "platform_trend" else [columns["visitors"]] if identifier == "traffic_trend" else list(columns.values())
    cells = [point["cells"][index] for point in series["series"]["current"] for index in selected]
    allowed = {"available", "partial"} if identifier == "platform_day_detail" else {"available"}
    available = any(cell[1] in allowed for cell in cells)
    reasons = [cell[2] for cell in cells if cell[2] is not None]
    no_rows = all(series["pointCoverage"][point["coverageRef"]]["rows"] == 0 for point in series["series"]["current"])
    reason = "no_records" if no_rows or not reasons or all(value == "no_records" for value in reasons) else next((value for value in ("missing_field", "missing_day", "incomplete_coverage") if value in reasons), reasons[0])
    return available, reason


def _capability(identifier, metric=None, *, reason="dependency_pending", message="所属来源能力尚未验收或接线", available=False):
    if metric is not None:
        available = metric.get("status") == "available"
        reason = metric.get("reasonCode") or "incomplete_coverage"
        if reason == "missing_order_no":
            reason = "missing_field"  # The native mean itself keeps its owning reason.
    return {"id": identifier, "status": "available" if available else "unavailable", "reasonCode": None if available else reason, "message": message}


def _sections(sources, context):
    """Capability projection only; amounts, ratios and contributions stay owned."""
    product = sources["products"]["data"] if sources["products"]["state"] == "ready" else None
    promotion = sources["promotion"]["data"] if sources["promotion"]["state"] == "ready" else None
    series = sources["productSeries"]["data"] if sources["productSeries"]["state"] == "ready" else None
    workflow = sources["workflow"]["data"] if sources["workflow"]["state"] == "ready" else None
    sales = sources["sales"]["data"] if sources["sales"]["state"] == "ready" else None
    finance = sources["finance"]["data"] if sources["finance"]["state"] == "ready" else None
    p = product["sections"] if product else {}
    a = promotion["sections"] if promotion else {}
    summary = p.get("summary", {})
    extras = p.get("efficiency", {}).get("metrics", {})
    result = {}
    product_metrics = {
        "platform_payment": "payment", "platform_quantity": "quantity", "platform_refund": "refundPayment",
        "visitors": "visitors", "customers": "customers", "conversion": "conversion",
    }
    extra_metrics = {
        "page_views": "pageViews", "favorites": "favorites", "add_cart_customers": "addCartCustomers", "add_cart_quantity": "addCartQuantity",
        "order_customers": "orderCustomers", "order_quantity": "orderQuantity", "order_payment": "orderPayment",
        "transaction_orders": "transactionOrders", "search_impressions": "searchImpressions", "search_clicks": "searchClicks",
        "search_click_rate": "searchClickRate", "search_visitors": "searchVisitors", "search_customers": "searchCustomers",
    }
    promotion_metrics = {"spend": "spend", "attributed_payment": "attributedPayment", "roas": "roas", "cpc": "cpc", "spend_rate": "spendRate"}
    sales_metrics = {"erp_net_sales": "netSales", "orders": "orders", "order_average_value": "orderAverageValue", "cost": "cost", "order_margin": "orderMargin",
                     "large_margin": "largeMargin", "large_margin_rate": "largeMarginRate", "return_amount": "returnAmount", "return_quantity": "returnQuantity"}
    for section in SECTION_KEYS:
        states = [sources[key]["state"] for key in SECTION_SOURCES[section]]
        state = "ready" if all(s == "ready" for s in states) else "partial" if "ready" in states else "error" if "error" in states else "unavailable"
        capabilities = []
        for identifier in CAPABILITY_IDS[section]:
            metric, available, reason = None, False, "dependency_pending"
            message = "所属来源能力尚未验收或接线"
            if identifier in product_metrics and product:
                metric = summary.get(product_metrics[identifier])
                message = "复用商品所属服务的同店同维度完整范围指标，非店铺去重人数"
            elif identifier in extra_metrics and product:
                metric = extras.get(extra_metrics[identifier])
                message = "复用商品所属服务的字段存在性与完整范围口径"
            elif identifier == "visitor_value" and product:
                metric = p.get("efficiency", {}).get("visitorValue")
                message = "商品累计访客价值，保留所属整数分/次数，非去重UV价值"
            elif identifier in {"product_changes", "growth_decline"} and product:
                compared = p.get("comparisons", {}).get("payment", {}).get("previous", {})
                available = p.get("growth", {}).get("state") == "ready" and compared.get("status") == "available"
                reason = compared.get("reasonCode") or "incomplete_baseline"
                message = "复用商品完整集合跨期配对贡献；缺基期不推算新增或下降"
            elif identifier == "traded_products" and product:
                metric = p.get("counts", {}).get("tradedProducts")
                message = "来源中成交商品数，不冒充全店在售全集"
            elif identifier == "category_contribution" and product:
                metric = summary.get("payment")
                message = "来源类目标签贡献；尚非官方版本化类目字典"
            elif identifier == "top_concentration" and product:
                shares = [p.get("structure", {}).get(k, {}) for k in ("top5Share", "top10Share")]
                available = all(m.get("status") == "available" for m in shares)
                reason = next((m.get("reasonCode") for m in shares if m.get("reasonCode")), "unverified_source")
                message = "复用所属服务完整集合TOP5/10集中度"
            elif identifier == "product_detail" and product:
                observed = p.get("counts", {}).get("dataProducts", {})
                available = observed.get("status") == "available" and (observed.get("value") or 0) > 0
                reason = observed.get("reasonCode") or "no_records"
                message = "按精确平台、店铺、维度、商品ID进入所属详情"
            elif section == "promotion" and promotion:
                if identifier == "promotion_detail":
                    rows = a.get("items", [])
                    available = any(row.get("drillable") is True and row.get("id") is not None and row.get("objectKind") == "product" for row in rows)
                    reason = "no_records" if not rows else "missing_field" if all(row.get("id") is None for row in rows) else "unverified_source"
                    message = "所属服务提供可靠精确身份后才开放推广对象详情；同店推广专题可独立进入"
                elif identifier in promotion_metrics:
                    metric = a.get("summary", {}).get(promotion_metrics[identifier])
                else:
                    metric = a.get("summary", {}).get("spend")
                if identifier != "promotion_detail":
                    message = "复用推广独立信封；京东SKU或天猫SPU分母、覆盖和归因定义保持"
            elif section == "dataQuality" and identifier in {"coverage", "field_availability", "source_freshness"} and "ready" in states:
                available = True
                message = "各所属信封分别保留店日缺口、字段状态与实际截止日"
            elif identifier == "comparability" and product:
                compared = p.get("comparisons", {}).get("payment", {}).get("previous", {})
                available = compared.get("status") == "available"
                reason = compared.get("reasonCode") or "incomplete_baseline"
                message = "两期可比较性保留商品所属服务结果；跨域金额不自动对账"
            elif identifier in {"inventory", "mapping"}:
                reason = "unverified_source"
                message = "当前档案/库存及历史映射须按精确商品读取各自快照，不套用到历史事实"
            elif identifier in {"unique_customers", "repeat_purchase", "b2b_share"}:
                reason = "unverified_source"
                message = "缺稳定匿名客户历史或企业购子集关系证明，不能推算去重、复购或B端占比"
            elif identifier in {"stay_time", "bounce_rate", "new_old_buyers"}:
                reason = "unverified_source"
                message = ("天猫导入适配器允许保存可选JSON字段；本范围字段存在性和所属聚合尚未核验"
                           if context["effectiveScope"]["platforms"] == ["天猫"]
                           else "本范围尚无已核验的所属字段投影或聚合证据")
            elif identifier in {"platform_trend", "platform_day_detail", "traffic_trend"} and series:
                available, reason = _series_capability(identifier, series)
                message = "复用所属全店三期序列；按固定列/字段覆盖解码，不从商品页求和"
            elif identifier == "events" and workflow:
                available = bool(workflow["items"])
                reason = "no_records"
                message = "既有经营记录的发生时间与原类型/状态；仅该页，不推断因果"
            elif identifier in sales_metrics and sales:
                metric = sales["periods"]["current"]["metrics"].get(sales_metrics[identifier])
                message = "ERP已导入记录范围及原生单位；observations不证明店日完整，成本/历史毛利未核验"
            elif identifier in {"erp_trend", "erp_detail"} and sales:
                available = any(restore_period_point(point)["facts"]["rowPresence"] for body in sales["owning"].values() if body is not None and "series" in body
                                for item in body["series"]["items"] for point in item["current"])
                reason = "no_records"
                message = "所属原生ERP序列；已导入业务日期记录、原数量/订单单位，不是全店结算或商品日排行"
            elif identifier == "annual_target" and finance:
                available = any(body["annual"]["state"] == "ready" and any(row["target"] is not None for row in body["annual"]["data"]["items"]) for body in (finance["owning"][index] for index in finance["annualReadRefs"]))
                reason = "no_records"
                message = "只读原全年度目标/进度，目标零仍为配置，进度零分母不可算"
            elif identifier in {"finance_month", "history"} and finance:
                indexes = [finance["periodReadRefs"]["yearAgo"]] if identifier == "history" else list(finance["periodReadRefs"].values())
                available = any(metric["status"] == "available" for index in indexes for metric in finance["owning"][index]["monthly"]["currentMetricStates"].values())
                reason = "unverified_source"
                message = "原自然月currentMetricStates的可靠字段，非日利润/目标摊分，三期原月份分别保留"
            if "ready" not in states:
                metric, available = None, False
                reason = "dependency_pending" if state == "unavailable" else "unverified_source"
            capabilities.append(_capability(identifier, metric, available=available, reason=reason, message=message))
        result[section] = {"state": state, "sources": SECTION_SOURCES[section], "capabilities": capabilities}
    return result


# 京东商智流量来源二级渠道编码标准映射（当导出源仅写入数值 channelId 时还原中文业务渠道名）
JD_TRAFFIC_CHANNEL_CODE_LABELS = {
    "1001": "自主访问",
    "1002": "我的京东",
    "1003": "购物车",
    "1004": "收藏与关注",
    "2001": "京东搜索",
    "2002": "类目导航",
    "2003": "京东首页及频道",
    "2004": "店铺首页及活动页",
    "2005": "站内商品推荐",
    "2006": "京东秒杀及促销活动",
    "2007": "京东直播与短视频",
    "2008": "京东主站自然搜索",
    "2009": "企业购及行业频道",
    "2010": "PLUS及会员专区",
    "2999": "站内其他免费流量",
    "3001": "京东快车（搜索付费）",
    "3002": "京挑客（联盟推广）",
    "3003": "京东展位（推荐付费）",
    "3004": "购物触点（推荐广告）",
    "3005": "全站营销（智能投放）",
    "3006": "品牌聚效与海投",
    "3999": "其他付费推广流量",
    "4001": "站外社媒及合作引流",
    "4999": "站外其他流量",
}


def _normalize_jd_traffic_channel(pcode: str | None, pname: str | None, raw: object = None) -> str:
    name_str = (pname or "").strip()
    code_str = (pcode or "").strip()
    if isinstance(raw, dict):
        for key in ("流量来源名称", "渠道名称", "二级流量来源", "channelName", "flowSourceName", "sourceName"):
            candidate = str(raw.get(key) or "").strip()
            if candidate and not candidate.isdigit():
                return candidate
    if name_str and not name_str.isdigit():
        return name_str
    token = code_str or name_str
    if not token:
        return ""
    if token in JD_TRAFFIC_CHANNEL_CODE_LABELS:
        return JD_TRAFFIC_CHANNEL_CODE_LABELS[token]
    if token.isdigit():
        prefix = token[0]
        group = "自主访问渠道" if prefix == "1" else "站内免费渠道" if prefix == "2" else "京准通付费渠道" if prefix == "3" else "站外引流渠道" if prefix == "4" else "商智渠道"
        return f"{group}（#{token}）"
    return token


def _num_val(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _int_val(value):
    n = _num_val(value)
    return int(round(n)) if n is not None else None


def _read_trade_overview_window(platform: str, shop_name: str, start_date: str, end_date: str, requested_days: int):
    completed = NetshopImportBatch.objects.filter(id=OuterRef("last_import_batch_id"), status="completed")
    qs = (
        NetshopRow.objects.filter(
            source="jd_shop_overview",
            dataset="trade_overview",
            platform=platform,
            shop_name=shop_name,
            business_date__gte=start_date,
            business_date__lte=end_date,
        )
        .filter(Exists(completed))
        .values_list("business_date", "metrics_json")
        .order_by("business_date")
    )
    rows = list(qs)
    if not rows:
        return None
    dates = set()
    visitors = page_views = amount_cents = customers = orders = quantity = add_cart_customers = add_cart_quantity = 0
    has_visitors = has_pv = has_amount = has_customers = has_orders = has_qty = has_cart_c = has_cart_q = False
    stay_weighted_sum = 0.0
    stay_weight = 0.0
    stay_simple_sum = 0.0
    stay_simple_count = 0
    cvr_simple_sum = 0.0
    cvr_simple_count = 0
    industry_sum = 0
    industry_count = 0
    for business_date, metrics in rows:
        if business_date:
            dates.add(business_date)
        m = metrics if isinstance(metrics, dict) else {}
        v = _int_val(m.get("visitors"))
        if v is not None:
            visitors += v
            has_visitors = True
        pv = _int_val(m.get("pageViews"))
        if pv is not None:
            page_views += pv
            has_pv = True
        amt = _int_val(m.get("transactionAmountCents"))
        if amt is not None:
            amount_cents += amt
            has_amount = True
        cust = _int_val(m.get("transactionCustomers"))
        if cust is not None:
            customers += cust
            has_customers = True
        ord_cnt = _int_val(m.get("transactionOrders"))
        if ord_cnt is not None:
            orders += ord_cnt
            has_orders = True
        qty = _int_val(m.get("transactionQuantity"))
        if qty is not None:
            quantity += qty
            has_qty = True
        cc = _int_val(m.get("addCartCustomers"))
        if cc is not None:
            add_cart_customers += cc
            has_cart_c = True
        cq = _int_val(m.get("addCartQuantity"))
        if cq is not None:
            add_cart_quantity += cq
            has_cart_q = True
        stay = _num_val(m.get("averageStaySeconds"))
        if stay is not None:
            stay_simple_sum += stay
            stay_simple_count += 1
            if v is not None and v > 0:
                stay_weighted_sum += stay * v
                stay_weight += v
        cvr = _num_val(m.get("conversionRate"))
        if cvr is not None:
            cvr_simple_sum += cvr
            cvr_simple_count += 1
        ind = _int_val(m.get("industryAvgAmountCents"))
        if ind is not None:
            industry_sum += ind
            industry_count += 1
    conversion_rate = None
    if has_visitors and has_customers and visitors > 0:
        conversion_rate = round(customers / visitors, 6)
    elif cvr_simple_count > 0:
        conversion_rate = round(cvr_simple_sum / cvr_simple_count, 6)
    avg_stay = None
    if stay_weight > 0:
        avg_stay = round(stay_weighted_sum / stay_weight, 2)
    elif stay_simple_count > 0:
        avg_stay = round(stay_simple_sum / stay_simple_count, 2)
    return {
        "coveredDays": len(dates),
        "requestedDays": requested_days,
        "visitors": visitors if has_visitors else None,
        "pageViews": page_views if has_pv else None,
        "transactionAmountCents": amount_cents if has_amount else None,
        "transactionCustomers": customers if has_customers else None,
        "transactionOrders": orders if has_orders else None,
        "transactionQuantity": quantity if has_qty else None,
        "addCartCustomers": add_cart_customers if has_cart_c else None,
        "addCartQuantity": add_cart_quantity if has_cart_q else None,
        "conversionRate": conversion_rate,
        "avgStaySeconds": avg_stay,
        "industryAvgAmountCents": industry_sum if industry_count > 0 else None,
    }


def _read_shop_insights(platform: str, shop_name: str, periods: dict[str, dict[str, object]]):
    if platform != "京东" or not shop_name:
        return None
    current = periods["current"]
    previous = periods["previous"]
    start_date = str(current["startDate"])
    end_date = str(current["endDate"])
    requested_days = int(current["days"])

    trade_cur = _read_trade_overview_window(platform, shop_name, start_date, end_date, requested_days)
    trade_prev = (
        _read_trade_overview_window(
            platform,
            shop_name,
            str(previous["startDate"]),
            str(previous["endDate"]),
            int(previous["days"]),
        )
        if trade_cur is not None
        else None
    )
    if trade_cur is not None:
        prev_v = trade_prev["visitors"] if trade_prev else None
        prev_cvr = trade_prev["conversionRate"] if trade_prev else None
        cur_v = trade_cur["visitors"]
        cur_cvr = trade_cur["conversionRate"]
        trade_cur["previousVisitors"] = prev_v
        trade_cur["previousConversionRate"] = prev_cvr
        trade_cur["visitorsChangeRatio"] = (
            round((cur_v - prev_v) / prev_v, 6)
            if cur_v is not None and prev_v is not None and prev_v > 0
            else None
        )
        trade_cur["conversionChangePoints"] = (
            round(cur_cvr - prev_cvr, 6)
            if cur_cvr is not None and prev_cvr is not None
            else None
        )

    completed = NetshopImportBatch.objects.filter(id=OuterRef("last_import_batch_id"), status="completed")

    traffic_qs = (
        NetshopRow.objects.filter(
            source="jd_traffic_source",
            dataset="traffic_source_daily",
            platform=platform,
            shop_name=shop_name,
            business_date__gte=start_date,
            business_date__lte=end_date,
        )
        .filter(Exists(completed))
        .values_list("business_date", "product_code", "product_name", "metrics_json", "raw_json")
    )
    traffic_dates = set()
    traffic_agg: dict[str, dict[str, object]] = {}
    for bdate, pcode, pname, metrics, raw_obj in traffic_qs:
        if bdate:
            traffic_dates.add(bdate)
        channel = _normalize_jd_traffic_channel(pcode, pname, raw_obj)
        if not channel:
            continue
        m = metrics if isinstance(metrics, dict) else {}
        bucket = traffic_agg.setdefault(
            channel,
            {
                "channel": channel,
                "pageViews": 0,
                "visitors": 0,
                "transactionCustomers": 0,
                "transactionAmountCents": 0,
                "hasPv": False,
                "hasVisitors": False,
                "hasCustomers": False,
                "hasAmount": False,
            },
        )
        pv = _int_val(m.get("pageViews"))
        if pv is not None:
            bucket["pageViews"] = int(bucket["pageViews"]) + pv
            bucket["hasPv"] = True
        v = _int_val(m.get("visitors"))
        if v is not None:
            bucket["visitors"] = int(bucket["visitors"]) + v
            bucket["hasVisitors"] = True
        c = _int_val(m.get("transactionCustomers"))
        if c is not None:
            bucket["transactionCustomers"] = int(bucket["transactionCustomers"]) + c
            bucket["hasCustomers"] = True
        amt = _int_val(m.get("transactionAmountCents"))
        if amt is not None:
            bucket["transactionAmountCents"] = int(bucket["transactionAmountCents"]) + amt
            bucket["hasAmount"] = True
    traffic_items = []
    for item in traffic_agg.values():
        v = int(item["visitors"]) if item["hasVisitors"] else None
        c = int(item["transactionCustomers"]) if item["hasCustomers"] else None
        amt = int(item["transactionAmountCents"]) if item["hasAmount"] else None
        traffic_items.append(
            {
                "channel": item["channel"],
                "pageViews": int(item["pageViews"]) if item["hasPv"] else None,
                "visitors": v,
                "transactionCustomers": c,
                "transactionAmountCents": amt,
                "conversionRate": round(c / v, 6) if v and v > 0 and c is not None else None,
                "uvValueCents": int(round(amt / v)) if v and v > 0 and amt is not None else None,
            }
        )
    traffic_items.sort(
        key=lambda row: (
            -(row["transactionAmountCents"] or 0),
            -(row["visitors"] or 0),
            row["channel"],
        )
    )
    traffic_sources = (
        {
            "coveredDays": len(traffic_dates),
            "requestedDays": requested_days,
            "totalChannels": len(traffic_items),
            "items": traffic_items[:50],
        }
        if traffic_items
        else None
    )

    words_qs = (
        NetshopRow.objects.filter(
            source="jd_search_words",
            dataset="search_words_daily",
            platform=platform,
            shop_name=shop_name,
            business_date__gte=start_date,
            business_date__lte=end_date,
        )
        .filter(Exists(completed))
        .values_list("business_date", "product_name", "product_code", "warehouse_type", "metrics_json")
    )
    words_dates = set()
    words_agg: dict[tuple[str, str], dict[str, object]] = {}
    scenes_set: set[str] = set()
    for bdate, pname, pcode, scene_raw, metrics in words_qs:
        if bdate:
            words_dates.add(bdate)
        keyword = (pname or pcode or "").strip()
        if not keyword or keyword in {"-100", "--", "null", "None"}:
            continue
        scene = (scene_raw or "").strip()
        if scene:
            scenes_set.add(scene)
        m = metrics if isinstance(metrics, dict) else {}
        bucket = words_agg.setdefault(
            (keyword, scene),
            {
                "keyword": keyword,
                "scene": scene,
                "searchUsers": 0,
                "impressions": 0,
                "clicks": 0,
                "transactionAmountCents": 0,
                "transactionOrders": 0,
                "transactionQuantity": 0,
                "transactionCustomers": 0,
                "hasUsers": False,
                "hasImp": False,
                "hasClicks": False,
                "hasAmt": False,
                "hasOrders": False,
                "hasQty": False,
                "hasCust": False,
            },
        )
        for field_key, metric_key, flag_key in (
            ("searchUsers", "searchVisitors", "hasUsers"),
            ("impressions", "searchImpressions", "hasImp"),
            ("clicks", "searchClicks", "hasClicks"),
            ("transactionAmountCents", "transactionAmountCents", "hasAmt"),
            ("transactionOrders", "transactionOrders", "hasOrders"),
            ("transactionQuantity", "transactionQuantity", "hasQty"),
            ("transactionCustomers", "transactionCustomers", "hasCust"),
        ):
            val = _int_val(m.get(metric_key))
            if val is not None:
                bucket[field_key] = int(bucket[field_key]) + val
                bucket[flag_key] = True
    word_items = []
    for item in words_agg.values():
        imp = int(item["impressions"]) if item["hasImp"] else None
        clk = int(item["clicks"]) if item["hasClicks"] else None
        amt = int(item["transactionAmountCents"]) if item["hasAmt"] else None
        ord_cnt = int(item["transactionOrders"]) if item["hasOrders"] else None
        cust = int(item["transactionCustomers"]) if item["hasCust"] else None
        denom_cvr = clk if clk and clk > 0 else (int(item["searchUsers"]) if item["hasUsers"] and int(item["searchUsers"]) > 0 else None)
        numer_cvr = cust if cust is not None else ord_cnt
        word_items.append(
            {
                "keyword": item["keyword"],
                "scene": item["scene"],
                "searchUsers": int(item["searchUsers"]) if item["hasUsers"] else None,
                "impressions": imp,
                "clicks": clk,
                "transactionAmountCents": amt,
                "transactionOrders": ord_cnt,
                "transactionQuantity": int(item["transactionQuantity"]) if item["hasQty"] else None,
                "transactionCustomers": cust,
                "ctr": round(clk / imp, 6) if imp and imp > 0 and clk is not None else None,
                "cvr": round(numer_cvr / denom_cvr, 6) if denom_cvr and numer_cvr is not None else None,
                "avgPriceCents": int(round(amt / ord_cnt)) if ord_cnt and ord_cnt > 0 and amt is not None else None,
            }
        )
    word_items.sort(
        key=lambda row: (
            -(row["transactionAmountCents"] or 0),
            -(row["clicks"] or 0),
            -(row["searchUsers"] or 0),
            row["keyword"],
        )
    )
    search_words = (
        {
            "coveredDays": len(words_dates),
            "requestedDays": requested_days,
            "totalKeywords": len(word_items),
            "scenes": sorted(scenes_set),
            "items": word_items[:100],
        }
        if word_items
        else None
    )

    b2b_qs = (
        NetshopRow.objects.filter(
            source="jd_b2b",
            dataset="b2b",
            platform=platform,
            shop_name=shop_name,
            business_date__gte=start_date,
            business_date__lte=end_date,
        )
        .filter(Exists(completed))
        .values_list("business_date", "sku_id", "product_name", "warehouse_type", "metrics_json", "raw_json")
    )
    b2b_dates = set()
    b2b_payment = 0
    b2b_orders = 0
    b2b_quantity = 0
    b2b_customers = 0
    has_b2b = False
    b2b_by_bu: dict[str, dict[str, object]] = {}
    b2b_by_product: dict[str, dict[str, object]] = {}
    b2b_by_province: dict[str, dict[str, object]] = {}
    for bdate, sku_id, pname, wtype, metrics, raw in b2b_qs:
        has_b2b = True
        if bdate:
            b2b_dates.add(bdate)
        m = metrics if isinstance(metrics, dict) else {}
        r = raw if isinstance(raw, dict) else {}
        amt = _int_val(m.get("transactionAmountCents"))
        if amt is None:
            raw_amt = _num_val(r.get("出库金额") or r.get("成交金额") or r.get("DealAmt"))
            amt = int(round(raw_amt * 100)) if raw_amt is not None else 0
        ord_cnt = _int_val(m.get("transactionOrders"))
        if ord_cnt is None:
            ord_cnt = _int_val(r.get("出库单量") or r.get("成交单量") or r.get("DealNum")) or 0
        qty = _int_val(m.get("transactionQuantity"))
        if qty is None:
            qty = _int_val(r.get("出库商品件数") or r.get("成交商品件数") or r.get("DealProNum")) or 0
        cust = _int_val(m.get("transactionCustomers"))
        if cust is None:
            cust = _int_val(r.get("出库人数") or r.get("成交客户数") or r.get("DealUser")) or 0
        b2b_payment += amt
        b2b_orders += ord_cnt
        b2b_quantity += qty
        b2b_customers += cust
        bu = (wtype or str(r.get("业务类型") or r.get("BU") or "")).strip() or "未标注"
        bu_bucket = b2b_by_bu.setdefault(bu, {"bu": bu, "paymentCents": 0, "orders": 0, "quantity": 0, "customers": 0})
        bu_bucket["paymentCents"] = int(bu_bucket["paymentCents"]) + amt
        bu_bucket["orders"] = int(bu_bucket["orders"]) + ord_cnt
        bu_bucket["quantity"] = int(bu_bucket["quantity"]) + qty
        bu_bucket["customers"] = int(bu_bucket["customers"]) + cust
        prov = str(r.get("省份") or r.get("ProvinceName") or "").strip() or "未标注"
        prov_bucket = b2b_by_province.setdefault(prov, {"province": prov, "paymentCents": 0, "orders": 0, "quantity": 0})
        prov_bucket["paymentCents"] = int(prov_bucket["paymentCents"]) + amt
        prov_bucket["orders"] = int(prov_bucket["orders"]) + ord_cnt
        prov_bucket["quantity"] = int(prov_bucket["quantity"]) + qty
        pkey = (sku_id or pname or "").strip()
        if pkey:
            prod_bucket = b2b_by_product.setdefault(
                pkey,
                {
                    "skuId": (sku_id or "").strip(),
                    "productName": (str(r.get("商品名称") or r.get("ProName") or "").strip() or (pname or pkey).strip()),
                    "category": str(r.get("三级类目") or r.get("ThirdCategoryName") or "").strip(),
                    "paymentCents": 0,
                    "orders": 0,
                    "quantity": 0,
                    "customers": 0,
                },
            )
            prod_bucket["paymentCents"] = int(prod_bucket["paymentCents"]) + amt
            prod_bucket["orders"] = int(prod_bucket["orders"]) + ord_cnt
            prod_bucket["quantity"] = int(prod_bucket["quantity"]) + qty
            prod_bucket["customers"] = int(prod_bucket["customers"]) + cust

    b2b_summary = None
    if has_b2b:
        shop_amt = trade_cur["transactionAmountCents"] if trade_cur else None
        share = (
            round(b2b_payment / shop_amt, 6)
            if shop_amt is not None and shop_amt > 0 and b2b_payment <= shop_amt
            else None
        )
        bu_items = sorted(b2b_by_bu.values(), key=lambda x: (-int(x["paymentCents"]), str(x["bu"])))
        prod_items = sorted(b2b_by_product.values(), key=lambda x: (-int(x["paymentCents"]), str(x["skuId"])))[:20]
        prov_items = sorted(b2b_by_province.values(), key=lambda x: (-int(x["paymentCents"]), str(x["province"])))[:10]
        b2b_summary = {
            "coveredDays": len(b2b_dates),
            "requestedDays": requested_days,
            "paymentCents": b2b_payment,
            "orders": b2b_orders,
            "quantity": b2b_quantity,
            "customers": b2b_customers,
            "shareOfShopPayment": share,
            "byBu": bu_items,
            "topProducts": prod_items,
            "topProvinces": prov_items,
        }

    from .keyword_ranks import read_shop_keyword_ranks

    keyword_ranks = read_shop_keyword_ranks(shop_name, end_date)

    if (trade_cur is None and traffic_sources is None and search_words is None and b2b_summary is None
            and keyword_ranks is None):
        return None
    result = {
        "tradeOverview": trade_cur,
        "trafficSources": traffic_sources,
        "searchWords": search_words,
        "b2bSummary": b2b_summary,
    }
    if keyword_ranks is not None:
        result["keywordRanks"] = keyword_ranks
    return result


def _can_parallelize() -> bool:
    return (
        connection.vendor == "postgresql"
        and not connection.in_atomic_block
        and connection.get_autocommit()
    )


def _run_in_worker(loader, deadline):
    close_old_connections()
    try:
        with connection.execute_wrapper(_sql_fence(deadline)):
            return loader()
    finally:
        if connection.connection is not None:
            connection.close()


def _execute_parallel_map(tasks: list[tuple[str, object]], deadline: float, *, max_workers: int) -> dict[str, object]:
    if not tasks:
        return {}
    if len(tasks) == 1 or not _can_parallelize():
        return {key: fn() for key, fn in tasks}
    results: dict[str, object] = {}
    with ThreadPoolExecutor(max_workers=min(max_workers, len(tasks))) as pool:
        futures = [(key, pool.submit(_run_in_worker, fn, deadline)) for key, fn in tasks]
        try:
            for key, future in futures:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise NetshopApiError("店铺全景读取超出65秒整体预算，请缩小日期范围", code="source_not_ready", status=503)
                results[key] = future.result(timeout=max(0.001, remaining))
        except TimeoutError as error:
            raise NetshopApiError("店铺全景读取超出65秒整体预算，请缩小日期范围", code="source_not_ready", status=503) from error
    return results


def _read_store_panorama_uncached(principal, params: QueryDict, *, pure_platform: bool = False):
    deadline = time.monotonic() + READER_SECONDS
    with connection.execute_wrapper(_sql_fence(deadline)):
        actor = actor_fence(principal)
        _budget(deadline)
        spec, table, expected_token = _validate(params)
        context = read_context(principal, spec, deadline=deadline)
        pure_skipped = {
            "state": "unavailable",
            "data": None,
            "reasonCode": "not_applicable",
            "message": "纯平台模式不读取ERP销售、月度财报或跨域工作流",
        }
        source_tasks = [
            ("products", lambda: _read_source(lambda: _read_products(principal, _products_query(params, table), deadline), deadline)),
            ("productSeries", lambda: _read_source(lambda: _read_series(principal, params, table["grain"], deadline), deadline)),
            ("promotion", lambda: _read_source(lambda: _read_promotion(principal, _promotion_query(params, spec["platforms"][0], table["grain"]), deadline), deadline)),
        ]
        if not pure_platform:
            source_tasks.extend([
                ("sales", lambda: _sales_source(principal, context, deadline, table["grain"])),
                ("finance", lambda: _finance_source(principal, context, deadline)),
                ("workflow", lambda: _read_source(lambda: read_panorama_workflow(principal, _workflow_scope(context), deadline=deadline), deadline)),
            ])
        sources = _execute_parallel_map(source_tasks, deadline, max_workers=3 if pure_platform else 4)
        if pure_platform:
            sources["sales"] = dict(pure_skipped)
            sources["finance"] = dict(pure_skipped)
            sources["workflow"] = dict(pure_skipped)
        if actor_fence(principal) != actor:
            raise NetshopApiError("全景取数期间账号权限版本变化", code="access_denied", status=403)
        _budget(deadline)
        contexts = [context]
        for source, dimension in (("products", spec["dimension"]), ("productSeries", spec["dimension"]), ("promotion", "sku" if spec["platforms"][0] == "京东" else "spu")):
            if sources[source]["state"] == "ready":
                owned = sources[source]["data"]["context"]
                _assert_context(owned, context, dimension=dimension)
                if source in {"products", "productSeries"} and owned["snapshotToken"] != context["snapshotToken"]:
                    raise NetshopApiError("商品信封不是全景同范围或版本", code="insights_revision_changed", status=409)
                contexts.append(owned)
        if any(sources[key]["state"] == "ready" for key in ("sales", "finance", "workflow")) and actor_fence(principal) != actor:
            raise NetshopApiError("跨域最终核验前账号权限版本变化", code="access_denied", status=403)
        verify_tasks = []
        for key, checker in (
            ("workflow", lambda: verify_panorama_workflow(principal, sources["workflow"]["data"], deadline=deadline)),
            ("sales", lambda: verify_panorama_sales(principal, context, sources["sales"]["data"], deadline=deadline)),
            ("finance", lambda: verify_panorama_finance(principal, context, sources["finance"]["data"], deadline=deadline)),
        ):
            if sources[key]["state"] == "ready":
                verify_tasks.append((key, lambda _checker=checker: _read_source(_checker, deadline)))
        verified = _execute_parallel_map(verify_tasks, deadline, max_workers=3)
        for key, checked in verified.items():
            if checked["state"] == "error":
                sources[key] = checked
        # Failed final source reads have now rolled back and relinquished
        # their body/revisions. Common netshop scope remains authoritative.
        for owned in contexts:
            _context_vector(owned, deadline)
        if actor_fence(principal) != actor:
            raise NetshopApiError("全景取数期间账号权限版本变化", code="access_denied", status=403)
        _budget(deadline)
        joined = contexts + [sources[key]["data"] for key in ("sales", "finance", "workflow") if sources[key]["state"] == "ready"]
        vector = _joined_vector(joined)
        token = _canonical_token({"schemaVersion": SCHEMA_VERSION, "scopeKey": context["scopeKey"], "sourceRevisions": vector,
                                  "tableFilter": {"q": table["q"], "pageSize": table["pageSize"], "grain": table["grain"]}})
        if expected_token and expected_token != token:
            raise NetshopApiError("全景sectionToken不属于本次范围或来源版本", code="insights_revision_changed", status=409)
        payload = {
            "schemaVersion": SCHEMA_VERSION, "context": context, "sectionToken": token, "tableScope": table,
            "joinedSourceRevisions": vector, "consistency": "revision_vector_checked", "sources": sources,
            "sections": _sections(sources, context),
            "limitations": [
                "平台成交、ERP净销售、财报利润和广告归因分开呈现，不自动对账或推断因果",
                "商品访客与客户为商品×日累计；SKU/SPU不能相加，广告点击不推算访客",
                "所属来源按各自实际截止与覆盖展示，版本一致不表示存在跨域原子快照",
                "尚未接线的所属consumer不代表业务零值或无记录，不执行导入或工作流补跑",
            ],
        }
        raw_outlet = spec["outlets"][0]
        plain_shop_name = (
            raw_outlet["shopName"]
            if isinstance(raw_outlet, dict)
            else (raw_outlet.split("\x1f", 1)[1] if "\x1f" in raw_outlet else str(raw_outlet))
        )
        shop_insights = _read_shop_insights(
            spec["platforms"][0],
            plain_shop_name,
            context["periods"],
        )
        if shop_insights is not None:
            payload["shopInsights"] = shop_insights
        if not bool(getattr(principal, "can_view_cost", True)) or (
            sources["sales"]["state"] == "ready" and bool(sources["sales"]["data"].get("costHidden"))
        ):
            payload["costHidden"] = True
        if len(_encode_response(payload)) > MAX_RESPONSE_BYTES:
            raise NetshopApiError("全景完整信封超过2MiB，请缩小范围", code="quality_incomplete", status=422)
        _budget(deadline)
        return payload


def read_store_panorama(principal, params: QueryDict):
    spec, table, expected_token = _validate(params)
    pure_platform = params.get("purePlatform") == "1"
    if not pure_platform or not can_use_cache(principal):
        return _read_store_panorama_uncached(principal, params, pure_platform=pure_platform)
    rev = revision_value()
    actor = actor_fence(principal)
    cache_params = params.copy()
    cache_params.pop("snapshotToken", None)
    cache_params.pop("sectionToken", None)
    cache_scope = {
        "spec": {k: v for k, v in spec.items() if k != "token"},
        "table": table,
        "purePlatform": True,
    }

    def _load():
        return _read_store_panorama_uncached(principal, cache_params, pure_platform=True)

    def _validate_cache():
        if revision_value() != rev:
            raise NetshopApiError("全景参与来源版本已变化，请重新读取", code="insights_revision_changed", status=409)
        if actor_fence(principal) != actor:
            raise NetshopApiError("全景取数期间账号权限版本变化", code="access_denied", status=403)

    payload = cached_netshop_read("store-panorama-pure", principal, cache_scope, rev, _load, _validate_cache)
    if spec.get("token") and payload.get("context", {}).get("snapshotToken") != spec["token"]:
        raise NetshopApiError("共享范围版本已变化", code="insights_revision_changed", status=409)
    if expected_token and payload.get("sectionToken") != expected_token:
        raise NetshopApiError("全景sectionToken不属于本次范围或来源版本", code="insights_revision_changed", status=409)
    return payload
