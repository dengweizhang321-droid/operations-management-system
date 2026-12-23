"""京东自营库存与出库在广东入仓监控中的展示值；不参与风险判定，也不并入任何汇总。

只供库存 reader 的广东入仓监控使用。BI 等复用 guangdong._project_items 的消费者没有
京东来源表权限，不得把这里的读取移入共用投影。
"""
from collections import defaultdict

from django.db.models import Max

from erp_reference.models import ErpComboItem

from .jd_logistics_models import JdLogisticsFact
from .jd_self_operated import KIND, MAX_ROWS, PREFIX
from .jd_sku_mapping import jd_sku_erp_codes

# 页面字段 -> 自营报表字段。报表只有近7/14/30日窗口，没有15日。
METRICS = {
    "selfOperatedStockQuantity": "availableQuantity",
    "selfOperatedInTransitQuantity": "purchaseInTransitQuantity",
    "selfOperatedOutbound7dQuantity": "outbound7dQuantity",
    "selfOperatedOutbound14dQuantity": "outbound14dQuantity",
    "selfOperatedOutbound30dQuantity": "outbound30dQuantity",
}
MAX_UNMATCHED = 50
DISCLOSURES = (
    "京东自营：库存为京东自营仓可用库存，在途为采购未到货，出库为京东自营仓近7/14/30日出库商品件数（不含厂直），取最新商智供应链库存报表全部配送中心合计；空值表示最新报表中没有对应该型号的自营商品，不等于0。",
    "京东自营仅展示，不参与广东仓风险判定，也不计入库存/在途汇总和销量汇总：广东仓发往京东自营的补货已计入广东仓出库，相加会重复。",
    "京东自营商品按吉客云网店商品中的京东商品编号对应货品编码；组合装按ERP组合关系折算到清单内的组成货品；未对应的自营商品单独列出，不猜测归类。",
)


def _sum(values):
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def _latest_products():
    """每个供应商最新数据日的自营商品，全部配送中心合计。"""
    facts = JdLogisticsFact.objects.filter(source_kind=KIND, department__id__startswith=PREFIX)
    days = list(facts.order_by().values("department_id").annotate(day=Max("business_date")))
    grouped = defaultdict(list)
    for scope in days:
        for data in facts.filter(department_id=scope["department_id"], business_date=scope["day"]).values_list("data", flat=True)[:MAX_ROWS]:
            grouped[data["goodsCode"]].append(data)
    products = {
        sku: {"goodsName": rows[0].get("goodsName", ""), **{field: _sum(row.get(source) for row in rows) for field, source in METRICS.items()}}
        for sku, rows in grouped.items()
    }
    return min((scope["day"] for scope in days), default=None), products


def _components(erp_codes, watched):
    """ERP 编码 -> [(清单内货品编码, 每套数量)]。编码本身在清单内时不再拆组合。"""
    result = {code: [(code, 1)] for code in erp_codes if code in watched}
    parents = sorted(set(erp_codes) - set(result))
    for parent, child, milli in (ErpComboItem.objects.filter(parent_code__in=parents, child_code__in=sorted(watched))
                                 .order_by("parent_code", "child_code").values_list("parent_code", "child_code", "child_quantity_milli")):
        if milli > 0 and milli % 1000 == 0:
            result.setdefault(parent, []).append((child, milli // 1000))
    return result


def attach_self_operated(items):
    """给监控行补充自营字段，返回自营数据日期与对应情况。"""
    business_date, products = _latest_products()
    mapping_date, erp_codes = jd_sku_erp_codes(products) if products else (None, {})
    components = _components(set(erp_codes.values()), {item["productCode"] for item in items}) if erp_codes else {}
    contributions = defaultdict(list)
    for sku in sorted(products):
        for code, per_set in components.get(erp_codes.get(sku), ()):
            contributions[code].append((sku, per_set))
    for item in items:
        linked = contributions.get(item["productCode"], [])
        for field in METRICS:
            item[field] = _sum(None if products[sku][field] is None else products[sku][field] * per_set for sku, per_set in linked)
        item["selfOperatedSkus"] = [sku for sku, _per_set in linked]
    unmatched = [{"goodsCode": sku, "goodsName": product["goodsName"], **{field: product[field] for field in METRICS}}
                 for sku, product in products.items() if sku not in erp_codes]
    unmatched.sort(key=lambda row: (-(row["selfOperatedOutbound30dQuantity"] or 0), row["goodsCode"]))
    return {
        "businessDate": business_date.isoformat() if business_date else None,
        "mappingDate": mapping_date or None,
        "skuCount": len(products),
        "linkedSkuCount": len({sku for linked in contributions.values() for sku, _per_set in linked}),
        "unmatchedSkuCount": len(unmatched),
        "unmatchedSkus": unmatched[:MAX_UNMATCHED],
    }
