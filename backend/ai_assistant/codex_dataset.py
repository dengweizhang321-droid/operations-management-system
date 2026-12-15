"""Verified projections of the central, permission-filtered netshop readers."""
from datetime import date, timedelta
import hashlib
import json
import os

from .policy import AiError, canonical, digest
from .pi_selection import DATASETS

PRODUCT = "pi_netshop_product_daily"
AD = "pi_netshop_promotion"
KEY = ["platform", "shop"]
PERIOD = ["startDate", "endDate"]
METRICS = {
    PRODUCT: {"transactionAmountCents": "平台成交金额", "refundAmountCents": "平台退款金额",
              "transactionQuantity": "成交件数", "visitors": "商品日访客累计", "transactionCustomers": "成交客户累计"},
    AD: {"spendCents": "推广花费", "netTransactionAmountCents": "推广归因净成交金额",
         "impressions": "曝光次数", "clicks": "点击次数", "netOrders": "净订单量"},
}
METRIC_VERSION = "2026-12-15.1"
RATIOS = {
    "conversionRate": ("商品日转化率", "transactionCustomers", "visitors"),
    "clickThroughRate": ("推广点击率", "clicks", "impressions"),
    "roas": ("归因净成交额与花费比", "netTransactionAmountCents", "spendCents"),
    "grossMarginRate": ("销售大毛利率", "netSalesCents-costAmountCents", "netSalesCents"),
    "averageOrderValueCents": ("客单价（件均价）", "netSalesExcludingAccessoriesCents", "netQuantity"),
}


def require(ok, message="数据来源、字段或日期覆盖不完整", code="incomplete_dataset"):
    if not ok:
        raise AiError(message, code, 409)


def dates(query):
    try:
        start, end = (date.fromisoformat(query[k]) for k in PERIOD)
        if 0 <= (end-start).days <= 365 and [start.isoformat(), end.isoformat()] == [query[k] for k in PERIOD]:
            return [(start+timedelta(days=i)).isoformat() for i in range((end-start).days+1)]
    except (ValueError, TypeError, KeyError):
        pass
    raise AiError("请提供 startDate 与 endDate，含首尾且不超过 366 天", "invalid_request", 400)


def projection(dataset, path, query, columns):
    if dataset not in DATASETS or path not in ("items", "daily"):
        raise AiError("该来源尚不能证明截止日、权限与完整性，仅支持网店商品和推广 items 或 daily", "access_denied", 403)
    dates(query)
    if (query.get("platform") not in ("京东", "天猫") or not isinstance(query.get("shop"), str)
            or not query["shop"].strip() or query["shop"].strip() != query["shop"]
            or set(query) - set(KEY + PERIOD + ["page", "limit"])):
        raise AiError("请指定唯一 platform 和 shop，完整交接不可使用模糊筛选")
    key = KEY + (["date"] if path == "daily" else ["id"])
    allowed = METRICS[dataset]
    if columns is None:
        columns = ["transactionAmountCents"] if dataset == PRODUCT else ["spendCents"]
    if any(c not in (*allowed, *key) for c in columns) or not set(columns).intersection(allowed):
        raise AiError("columns 需选择已核验指标，主键自动附加。可选 " + "、".join(allowed))
    return key + [c for c in columns if c in allowed]


def aggregate(values, grain):
    """Recompute from additive inputs. Never average per-row rates or assume missing values are zero."""
    result = {}
    for field, (name, numerator, denominator) in RATIOS.items():
        args = numerator.split("-")
        if not all(type(values.get(k)) is int for k in [*args, denominator]):
            continue
        n = values[args[0]] - (values[args[1]] if len(args) == 2 else 0)
        d = values[denominator]
        result[field] = dict(name=name, definitionVersion=METRIC_VERSION, grain=grain, additiveDimensions=[],
                             unit="CNY_cents" if field.endswith("Cents") else "ratio",
                             numerator=numerator, denominator=denominator, zeroPolicy="unavailable",
                             value=n/d if d and (d > 0 or field in ("grossMarginRate", "averageOrderValueCents")) else None)
    return result


def source_page(request, envelope, page):
    dataset, path, query, fields = (request[k] for k in ("dataset", "collection", "query", "columns"))
    data, source = envelope["data"], envelope.get("source", {})
    applied, units = data.get("filtersApplied", {}), data.get("units", {})
    require(envelope.get("dataset") == dataset and source.get("domain") == "netshop"
            and source.get("tool") == "get_pi_netshop_performance_page"
            and envelope.get("timezone") == "Asia/Shanghai" and envelope.get("freshness")
            and data.get("dataset") == ("product_daily" if dataset == PRODUCT else "promotion")
            and data.get("monetaryUnit") == "cents" and units.get("monetary") == "CNY_cents"
            and units.get("visitor") == "product_day_sum" and not data.get("aiCompaction")
            and not data.get("truncatedFields") and isinstance(data.get("sourceRevision"), str) and data["sourceRevision"].strip())
    require(applied.get("platforms") == [query["platform"]] and applied.get("shop") == query["shop"]
            and all(applied.get(k) == query[k] for k in PERIOD)
            and data.get("requestedPeriod") == {k: query[k] for k in PERIOD})
    expected = dates(query)
    if not data.get("items") and not data.get("daily"):
        raise AiError("指定范围没有记录，不能解释为零", "no_records", 409)
    coverage = data.get("coverage", {})
    cutoff = data.get("dataCutoffDate")
    require(isinstance(cutoff, str) and len(cutoff) == 10, "来源截止日期无效")
    require(coverage.get("actualDates" if dataset == PRODUCT else "promotionDates") == expected
            and envelope.get("dataCutoffDate") == data.get("dataCutoffDate")
            and date.fromisoformat(cutoff).isoformat() == cutoff and cutoff >= expected[-1],
            "日期覆盖不全，请缩短查询范围", "date_not_covered")
    if path == "daily":
        proof = data.get("dailyPagination", {})
        require(page == 1 and proof.get("truncated") is False and
                proof.get("total") == proof.get("returned") == len(data[path]) == len(expected)
                and [r.get("date") for r in data[path]] == expected)
    output = []
    for row in data[path]:
        if path == "items":
            require(row.get("platform") == query["platform"] and
                    (row.get("shopNames") == [query["shop"]] if dataset == PRODUCT else row.get("shopName") == query["shop"]))
            require(isinstance(row.get("id"), str) and row["id"] and not row.get("datesTruncated"))
            if dataset == PRODUCT:
                require(all(row.get("fieldAvailability", {}).get(k, {}).get("complete") is True for k in fields[3:]))
        require(all(type(row.get(k)) is int and abs(row[k]) < 2**53 for k in fields[3:]))
        output.append({**{k: query[k] for k in KEY}, **{k: row[k] for k in fields[2:]}})
    controls = {k: data["summary"].get(k) for k in fields[3:]}
    require(all(type(v) is int for v in controls.values()))
    return output, controls


def validate(request, rows, sources, manifest):
    fields, path, dataset = (request[k] for k in ("columns", "collection", "dataset"))
    require(rows and sources and manifest["rows"] == len(rows) and manifest["pages"] == len(sources)
            and not manifest["warnings"] and manifest["dataCutoffDate"]
            and all(set(r) == set(fields) for r in rows))
    pos = 0
    for i, s in enumerate(sources, 1):
        require(s["ordinal"] == i and s["rows"] > 0 and s["pageHash"] == digest(rows[pos:pos+s["rows"]])
                and all(s[k] == sources[0][k] for k in ("source", "domainRevision", "units", "dataCutoffDate", "controls")))
        pos += s["rows"]
    require(pos == len(rows) and len({tuple(r[k] for k in fields[:3]) for r in rows}) == pos,
            "主键重复或分页缺失，已停止计算")
    totals = {k: sum(r[k] for r in rows) for k in fields[3:]}
    require(totals == sources[0]["controls"] and all(abs(t) < 2**53 for t in totals.values()),
            "明细合计与来源汇总不符，已停止计算")
    units = {k: ("CNY_cents" if k.endswith("Cents") else "product_day_sum" if k == "visitors" else "count")
             for k in totals}
    grain = "平台×店铺×自然日" if path == "daily" else "平台×店铺×期间内商品"
    specs = {k: dict(name=METRICS[dataset][k], definitionVersion=METRIC_VERSION, grain=grain, unit=units[k],
                     additiveDimensions=[fields[2]], numerator=k, denominator=None, zeroPolicy="observed_only")
             for k in totals}
    manifest.update(primaryKey=fields[:3], grain=grain, metricDefinitions=specs, totals=totals,
                    ratios=aggregate(totals, grain), timezone="Asia/Shanghai",
                    units={**{k: "identity" for k in fields[:3]}, **units}, querySha256=digest(request))


def receipt(row, file, op):
    m = json.loads(row.manifest_json)
    req = json.loads(row.query_json)
    file_manifest = json.loads(file.manifest_json)
    require(row.status == "succeeded" and file.operation_id == op.id and file.session_id == op.session_id
            and file.owner_email == op.session.owner_email and file.scope_json == op.scope_json
            and file.generation == op.generation and file.direction == "export" and file.id == row.file_id
            and all(file_manifest.get(k) == v for k, v in m.items()) and m.get("complete") is True and not m.get("warnings")
            and m.get("querySha256") == row.request_digest == digest(req) and m.get("dataset") == req.get("dataset")
            and m.get("fields") == req.get("columns") and m.get("dataCutoffDate") and m.get("pageProvenanceSha256")
            and m.get("domainRevisions") and m["domainRevisions"][0] and m.get("sha256") == file.sha256)
    return m


def check_reuse(file, session):
    """Recheck the original receipt when an explicit reference crosses turns.

    Do not call principal_for_work on the completed source operation. The
    current request already checked the actor and scope on the live session.
    """
    from . import pi_selection
    from .pi_models import PiExport
    if os.getenv("AI_CODEX_DATASET_ENABLED") != "true":
        raise AiError("数据集交接已停用，不能继续引用", "access_denied", 403)
    row = PiExport.objects.select_related("operation__session").filter(
        operation_id=file.operation_id, file_id=file.pk).first()
    require(row and row.operation.session_id == session.id and session.owner_email == file.owner_email
            and session.generation == file.generation and session.actor_role == row.operation.actor_role
            and session.scope_json == file.scope_json and session.actor_role in ("admin", "operator", "analyst")
            and json.loads(row.operation.payload_json).get("engine") == "codex",
            "原数据集已离开当前授权范围")
    manifest = receipt(row, file, row.operation)
    req = json.loads(row.query_json)
    selection = pi_selection.for_operation(row.operation)
    require(req.get("codexReference") is True and canonical(selection) == session.selection_json
            and projection(req["dataset"], req["collection"], req["query"], req["columns"]) == req["columns"]
            and pi_selection.validate_dataset(req["dataset"], req["query"], selection) == req["query"]
            and manifest["query"] == req["query"], "数据集字段或门店约束已变化")


def reconcile(pair):
    require(set(pair) == DATASETS, "请选择同一范围的商品和推广日表")
    amounts = {}
    baseline = None
    for dataset, field in ((PRODUCT, "transactionAmountCents"), (AD, "spendCents")):
        manifest, raw = pair[dataset]
        require(manifest["collection"] == "daily" and manifest["primaryKey"] == KEY + ["date"]
                and manifest["sha256"] == hashlib.sha256(raw).hexdigest())
        basis = [manifest["query"][k] for k in KEY+PERIOD] + [manifest["domainRevisions"]]
        require(baseline in (None, basis), "日期、店铺或源版本不一致")
        baseline = basis
        parsed = json.loads(raw)
        rows = parsed["rows"]
        require(parsed["dataset"] == dataset and len(rows) == manifest["rows"] == len(dates(manifest["query"]))
                and all([r[k] for k in KEY] == basis[:2] and type(r.get(field)) is int for r in rows))
        amounts[field] = {r["date"]: r[field] for r in rows}
        require(sorted(amounts[field]) == dates(manifest["query"])
                and sum(amounts[field].values()) == manifest["totals"][field], "键覆盖或合计不一致")
    aligned = [{"date": day, **{k: v[day] for k, v in amounts.items()}} for day in dates(manifest["query"])]
    return {"matchedDays": len(aligned), "alignedSha256": digest(aligned),
            "totals": {k: sum(v.values()) for k, v in amounts.items()}, "scope": dict(zip(KEY+PERIOD, baseline)),
            "basis": "平台成交金额与推广花费，均为人民币分，非 ERP 净销售额"}


def describe_result(name, args, result):
    """Interpret only fields actually returned to the current caller by an authorized central reader."""
    if not isinstance(result.get("data"), dict) or result.get("ok") is not True:
        return result
    data = result["data"]
    if name == "query_system_dataset":
        nested = data.get("data")
        source = data.get("source")
        if not isinstance(nested, dict) or not isinstance(source, dict):
            return result
        name, args = source.get("tool"), data.get("query", {})
        if not isinstance(args, dict) or name == "query_system_dataset":
            return result
        inner = describe_result(name, args, {"ok": True, "data": nested})
        return {**result, "data": {**data, "data": inner["data"]}}
    if name == "get_inventory_health":
        return {**result, "data": {**data, "metricBasis": {
            "definitionVersion": METRIC_VERSION, "grain": "库存快照", "additiveAcrossDates": False,
            "salesWindow": "截至销售水位的 30 个自然日正向销量，退款不冲减备货需求"}}}
    if name not in ("get_sales_summary", "get_sales_category_analysis"):
        return result
    is_category = name == "get_sales_category_analysis"
    if is_category:
        options = data.get("categoryOptions") or {}
        visible = options.get("items", [])
        applied = data.get("filtersApplied") or {}
        codes = applied.get("productCodes", [])
        queries = args.get("productQueries", [])
        categories = args.get("categories", [])
        if (any(c not in visible for c in categories) or any(q in visible for q in queries)
                or (queries and len(codes) != len(queries)) or not data.get("totalMatched")):
            # Product-name resolution can otherwise combine several codes into one apparent answer.
            # Do not forward the provisional totals or historical product codes.
            return {**result, "data": {
                "status": "clarify" if queries or categories else "no_records",
                "categoryOptions": options, "range": data.get("range"),
                "resolution": "请在可见品类中精确选择，或使用货品编码重查。未匹配不代表零销量。"}}
    current = data.get("summary" if is_category else "current")
    if not isinstance(current, dict):
        return result
    cutoff = data.get("dataCutoffDate")
    status = "observed"
    if not isinstance(cutoff, str) or not cutoff or current.get("lineCount") == 0:
        status = "no_records"
    elif isinstance(args.get("endDate"), str) and args["endDate"] > cutoff:
        status = "date_not_covered"
    definitions = {}
    for key, label in (("netSalesCents", "净销售额（已扣退款）"), ("netQuantity", "净数量"),
                       ("grossProfitCents", "订单毛利（导入毛利合计）"), ("costAmountCents", "货品成本")):
        if type(current.get(key)) is int:
            definitions[key] = dict(name=label, grain="销售明细", definitionVersion=METRIC_VERSION,
                                    unit="件" if key == "netQuantity" else "CNY_cents",
                                    additiveDimensions=["日期", "渠道", "店铺"], numerator=key, denominator=None,
                                    zeroPolicy="observed_only")
    checked = aggregate(current, "所选期间") if status == "observed" else {}
    return {**result, "data": {**data, "metricBasis": {"status": status, "timezone": "Asia/Shanghai",
            "definitions": definitions, "ratios": {k: v for k, v in checked.items() if k in current},
            "currencyScale": 100}}}
