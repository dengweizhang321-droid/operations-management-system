"""Verified projections of the central, permission-filtered sales and netshop readers."""
from datetime import date, timedelta
import hashlib
import json
import re

from .policy import AiError, canonical, digest
from . import codex_domain_datasets, codex_sales, pi_selection

ERP = codex_sales.DATASET

PRODUCT = "pi_netshop_product_daily"
AD = "pi_netshop_promotion"
DATASETS = {PRODUCT, AD, ERP}
REVISION = re.compile(r"[0-9]+:[a-f0-9]{12}")
SHA = re.compile(r"[0-9a-f]{64}")
KEY = ["platform", "shop"]
PERIOD = ["startDate", "endDate"]
METRICS = {
    ERP: codex_sales.METRICS,
    PRODUCT: {"transactionAmountCents": "商品日成交金额（SPU）", "refundAmountCents": "平台退款金额",
              "transactionQuantity": "成交件数", "visitors": "商品日访客累计", "transactionCustomers": "成交客户累计"},
    AD: {"spendCents": "推广花费", "netTransactionAmountCents": "推广归因净成交金额"},
}
METRIC_VERSION = "2026-12-15.1"
RATIOS = {
    "conversionRate": ("商品日转化率", "transactionCustomers", "visitors"),
    "roas": ("归因净成交额与花费比", "netTransactionAmountCents", "spendCents"),
    "refundRate": ("退款金额占比", "refundAmountCents", "grossSalesCents"),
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
    if codex_domain_datasets.is_domain_dataset(dataset):
        return codex_domain_datasets.validate_request(dataset, path, query, columns)
    if dataset not in DATASETS or path not in ("items", "daily"):
        raise AiError("该来源尚不能证明截止日、权限与完整性，仅支持网店商品、推广和 ERP 的 items 或 daily", "access_denied", 403)
    dates(query)
    if (type(query.get("page", 1)) is not int or query.get("page", 1) != 1
            or type(query.get("limit", 1)) is not int or not 1 <= query.get("limit", 1) <= 20):
        raise AiError("数据集必须从第一页连续读取，单页 1 到 20 条")
    extra = ["page", "limit"]
    if dataset == ERP:
        codex_sales.validate_query(query)
        extra = ["window", "limit", "channel"]
        if query.get("window", "current") != "current":
            raise AiError("交接只接受本期数据")
    if ((dataset != ERP and query.get("platform") not in ("京东", "天猫")) or not isinstance(query.get("shop"), str)
            or not query["shop"].strip() or query["shop"].strip() != query["shop"]
            or set(query) - set(KEY + PERIOD + extra)):
        raise AiError("请指定唯一 platform 和 shop，完整交接不可使用模糊筛选")
    key = KEY + (["date"] if path == "daily" else ["id"])
    if dataset == ERP:
        key += ["channel"] + (["date"] if path == "items" else [])
    allowed = METRICS[dataset]
    if columns is None:
        columns = [{PRODUCT: "transactionAmountCents", AD: "spendCents", ERP: "netSalesCents"}[dataset]]
    if (not isinstance(columns, list) or any(not isinstance(c, str) or c not in (*allowed, *key) for c in columns)
            or not set(columns).intersection(allowed) or len(set(columns)) != len(columns)):
        raise AiError("columns 需选择已核验指标，主键自动附加。可选 " + "、".join(allowed))
    return key + [c for c in columns if c in allowed]


def unit(field):
    if field.endswith("Cents"):
        return "CNY_cents"
    if field in {"visitors", "transactionCustomers"}:
        return "product_day_sum"
    return "count"


def aggregate(values, grain):
    """Recompute from additive inputs. Never average per-row rates or assume missing values are zero."""
    if "costCents" in values:
        values = {**values, "costAmountCents": values["costCents"]}
    result = {}
    for field, (name, numerator, denominator) in RATIOS.items():
        args = numerator.split("-")
        if not all(type(values.get(k)) is int for k in [*args, denominator]):
            continue
        n = values[args[0]] - (values[args[1]] if len(args) == 2 else 0)
        d = values[denominator]
        result[field] = dict(name=name, definitionVersion=METRIC_VERSION, grain=grain, additiveDimensions=[],
                             unit="CNY_cents" if field.endswith("Cents") else "ratio",
                             numerator=numerator.replace("costAmountCents", "costCents") if "costCents" in values else numerator,
                             denominator=denominator, zeroPolicy="unavailable",
                             value=n/d if d and (d > 0 or field in ("grossMarginRate", "averageOrderValueCents")) else None)
    return result


def source_page(request, envelope, page):
    dataset, path, query, fields = (request[k] for k in ("dataset", "collection", "query", "columns"))
    data, source = envelope["data"], envelope.get("source", {})
    applied, units = data.get("filtersApplied", {}), data.get("units", {})
    require(envelope.get("dataset") == dataset and source.get("domain") == "netshop"
            and data.get("sourceDomain") == "netshop" and data.get("consistency") == "live_per_page"
            and isinstance(envelope.get("freshness"), dict) and envelope.get("queriedAt")
            and envelope.get("query") == {**query, "page": page, "dataset": data.get("dataset")}
            and source.get("tool") == "get_pi_netshop_performance_page"
            and envelope.get("timezone") == "Asia/Shanghai" and envelope.get("freshness")
            and data.get("dataset") == ("product_daily" if dataset == PRODUCT else "promotion")
            and data.get("monetaryUnit") == "cents" and units.get("monetary") == "CNY_cents"
            and units.get("visitor") == "product_day_sum" and not data.get("aiCompaction")
            and not data.get("truncatedFields") and isinstance(data.get("sourceRevision"), str) and REVISION.fullmatch(data["sourceRevision"]))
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
    # Summary-level presence is mandatory even for daily rows: the reader
    # may encode an absent numeric field as zero in its display projection.
    if dataset == PRODUCT:
        require(data.get("dimension") == "spu" and data.get("visitorAggregation") == "product_day_sum"
                and SHA.fullmatch(data.get("snapshotToken", ""))
                and coverage.get("missingDates") == [] and coverage.get("truncated") is False
                and coverage.get("total") == coverage.get("returned") == len(expected)
                and all(data.get("summaryFieldAvailability", {}).get(k, {}).get("complete") is True
                        for k in fields[3:]), "商品日来源字段、店铺或日期不完整")
    else:
        require(coverage.get("complete") is True and coverage.get("intersectionDates") == expected
                and coverage.get("intersectionTruncated") is False
                and coverage.get("matchedShopDatePairs") == coverage.get("expectedShopDatePairs") == len(expected)
                and coverage.get("missingPromotionDates") == [] and coverage.get("missingProductDailyDates") == [],
                "推广原始字段、成交或同店日期覆盖不完整", "date_not_covered")
    if path == "items":
        page_info = data["pagination"]
        require(type(page_info.get("returned")) is int and page_info["returned"] == len(data[path])
                and page_info["total"] == data["summary"]["productCount"])
    if path == "daily":
        proof = data.get("dailyPagination", {})
        require(page == 1 and proof.get("truncated") is False
                and type(proof.get("total")) is int and type(proof.get("returned")) is int and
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
    require(all(type(v) is int and abs(v) < 2**53 for v in controls.values()))
    if dataset == AD:
        summary = data["summary"]
        if "storeLevel" in summary:
            # The owning reader can prove only spend for shop-level subjects.
            # Do not fabricate or allocate their other metrics to products.
            store = summary["storeLevel"].get("spendCents")
            require(query["platform"] == "天猫" and type(store) is int and abs(store) < 2**53)
            if path == "items":
                require(set(controls) == {"spendCents"}, "有店铺级推广时，商品级仅能核实花费")
                controls["spendCents"] -= store
            controls["storeLevelSpendCents"] = store
        if path == "daily" and "spendCents" in controls:
            payment = summary.get("platformPaymentAmountCents")
            require(type(payment) is int and abs(payment) < 2**53
                    and all(type(item.get("platformPaymentAmountCents")) is int for item in data[path])
                    and sum(item["platformPaymentAmountCents"] for item in data[path]) == payment
                    and summary["matchedRange"]["spendCents"] == controls["spendCents"]
                    and summary["matchedRange"]["platformPaymentAmountCents"] == payment)
            controls["platformPaymentAmountCents"] = payment
    return output, controls


def validate(request, rows, sources, manifest):
    fields, path, dataset = (request[k] for k in ("columns", "collection", "dataset"))
    expected = set(fields) | ({"id"} if dataset == ERP else set())
    require(rows and sources and manifest["rows"] == len(rows) and manifest["pages"] == len(sources)
            and not manifest["warnings"] and manifest["dataCutoffDate"]
            and all(set(r) == expected for r in rows))
    pos = 0
    for i, s in enumerate(sources, 1):
        require(s["ordinal"] == i and s["rows"] > 0 and s["pageHash"] == digest(rows[pos:pos+s["rows"]])
                and all(s[k] == sources[0][k] for k in ("source", "domainRevision", "snapshot", "units", "dataCutoffDate", "controls")))
        pos += s["rows"]
    primary = KEY + (["channel"] if dataset == ERP else []) + ["date" if path == "daily" else "id"]
    metrics = [k for k in fields if k in METRICS[dataset]]
    require(pos == len(rows) and len({row["id"] if dataset == ERP else tuple(row[k] for k in primary)
                                     for row in rows}) == pos, "主键重复或分页缺失，已停止计算")
    totals = {k: sum(r[k] for r in rows) for k in metrics}
    if dataset == ERP:
        require(sorted({r["date"] for r in rows}) == dates(request["query"]), "发货业务日有缺口", "date_not_covered")
        manifest["sourceRows"] = len(rows)
        if path == "daily":
            daily = {}
            for row in rows:
                day = daily.setdefault(row["date"], {k: row[k] for k in primary})
                for k in metrics:
                    day[k] = day.get(k, 0) + row[k]
                    require(abs(day[k]) < 2**53)
            rows[:] = [daily[day] for day in sorted(daily)]
            manifest["rows"] = len(rows)
    controls = sources[0]["controls"]
    require(totals == {k: controls.get(k) for k in totals} and all(abs(t) < 2**53 for t in totals.values()),
            "明细合计与来源汇总不符，已停止计算")
    units = {k: unit(k) for k in totals}
    grain = "平台×店铺×自然日" if path == "daily" else "平台×店铺×期间内商品"
    if dataset == ERP:
        grain = "平台×店铺×渠道×发货业务日" if path == "daily" else "平台×店铺×渠道×发货业务明细"
    specs = {k: dict(name=METRICS[dataset][k], definitionVersion=METRIC_VERSION, grain=grain, unit=units[k],
                     additiveDimensions=[primary[-1]], numerator=k, denominator=None, zeroPolicy="observed_only")
             for k in totals}
    if "storeLevelSpendCents" in controls:
        manifest["storeLevel"] = {"spendCents": controls["storeLevelSpendCents"],
                                  "included": path == "daily", "allocatedToProducts": False}
    if "platformPaymentAmountCents" in controls:
        payment = controls["platformPaymentAmountCents"]
        manifest["promotionBasis"] = {"platformPaymentAmountCents": payment,
            "dimension": "sku" if request["query"]["platform"] == "京东" else "spu",
            "spendRate": totals["spendCents"] / payment if payment > 0 else None}
    manifest.update(metricVersion=METRIC_VERSION, asOf=manifest["dataCutoffDate"], queriedAt=sources[-1]["queriedAt"],
                    primaryKey=primary, grain=grain, metricDefinitions=specs, totals=totals,
                    ratios=aggregate(totals, grain), timezone="Asia/Shanghai",
                    units={**{k: "identity" for k in fields if k not in metrics}, **units}, querySha256=digest(request))


def receipt(row, file, op):
    req = json.loads(row.query_json)
    if codex_domain_datasets.is_domain_dataset(req.get("dataset")):
        return codex_domain_datasets.verify_receipt(row, file, op)
    m = json.loads(row.manifest_json)
    file_manifest = json.loads(file.manifest_json)
    erp = req.get("dataset") == ERP
    if erp:
        require(op.actor_role == "admin" and op.scope_json == "null" and pi_selection.for_operation(op) is None)
    revision = codex_sales.REVISION if erp else REVISION
    primary = KEY + (["channel"] if erp else []) + ["date" if req.get("collection") == "daily" else "id"]
    metrics = set(req["columns"]).intersection(METRICS.get(req.get("dataset"), {}))
    require(m.get("asOf") == m.get("dataCutoffDate") == req["query"]["endDate"] and m.get("queriedAt")
            and req.get("codexReference") is True and row.operation_id == op.pk and op.kind == "prompt"
            and m.get("metricVersion") == METRIC_VERSION and m.get("sourceDomain") == ("sales" if erp else "netshop")
            and m.get("collection") == req.get("collection") and m.get("query") == req.get("query")
            and m.get("primaryKey") == primary and m.get("timezone") == "Asia/Shanghai"
            and set(m.get("totals", {})) == set(m.get("metricDefinitions", {})) == metrics and metrics
            and m.get("units") and set(m["units"]) == set(req["columns"])
            and type(m.get("rows")) is int and m["rows"] > 0 and type(m.get("pages")) is int and m["pages"] > 0
            and m.get("warnings") == [] and m.get("revisionCoverage") == "observed"
            and len(m.get("domainRevisions", [])) == 1 and revision.fullmatch(m["domainRevisions"][0])
            and SHA.fullmatch(m.get("pageProvenanceSha256", "")) and SHA.fullmatch(file.sha256)
            and file.mime_type == "application/json" and file_manifest.get("sizeBytes") == file.size_bytes
            and row.status == "succeeded" and file.operation_id == op.id and file.session_id == op.session_id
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
    from .pi_models import PiExport
    if not pi_selection.codex_datasets_enabled():
        raise AiError("数据集交接已停用，不能继续引用", "access_denied", 403)
    row = PiExport.objects.select_related("operation__session").filter(
        operation_id=file.operation_id, file_id=file.pk).first()
    require(row and row.operation.session_id == session.id and row.operation.epoch == session.epoch
            and row.operation.generation == session.generation and session.owner_email == file.owner_email
            and session.generation == file.generation and session.actor_role == row.operation.actor_role
            and session.scope_json == file.scope_json and session.actor_role in ("admin", "operator", "analyst")
            and json.loads(row.operation.payload_json).get("engine") == "codex",
            "原数据集已离开当前授权范围")
    manifest = receipt(row, file, row.operation)
    req = json.loads(row.query_json)
    selection = pi_selection.for_operation(row.operation)
    if req.get("dataset") == ERP or codex_domain_datasets.is_domain_dataset(req.get("dataset")):
        require(session.actor_role == "admin" and session.scope_json == "null" and selection is None)
    expected_columns = ["snapshot"] if codex_domain_datasets.is_domain_dataset(req.get("dataset")) else req["columns"]
    require(req.get("codexReference") is True and canonical(selection) == session.selection_json
            and projection(req["dataset"], req["collection"], req["query"], None if codex_domain_datasets.is_domain_dataset(req.get("dataset")) else req["columns"]) == expected_columns
            and pi_selection.validate_dataset(req["dataset"], req["query"], selection) == req["query"]
            and manifest["query"] == req["query"], "数据集字段或门店约束已变化")


def reconcile(pair):
    erp = ERP in pair
    source = ERP if erp else PRODUCT
    require(set(pair) == {source, AD}, "请选择同一范围的商品或 ERP 与推广日表")
    amounts = {}
    baseline = None
    for dataset, field in ((source, "netSalesCents" if erp else "transactionAmountCents"), (AD, "spendCents")):
        manifest, raw = pair[dataset]
        require(manifest["collection"] == "daily" and manifest["primaryKey"] == KEY + (["channel"] if dataset == ERP else []) + ["date"]
                and manifest["sha256"] == hashlib.sha256(raw).hexdigest())
        basis = [manifest["query"][k] for k in KEY+PERIOD] + ([] if erp else [manifest["domainRevisions"]])
        require(baseline in (None, basis), "日期、店铺或源版本不一致")
        baseline = basis
        parsed = json.loads(raw)
        rows = parsed["rows"]
        require(parsed["dataset"] == dataset and len(rows) == manifest["rows"] == len(dates(manifest["query"]))
                and all([r[k] for k in KEY] == basis[:2] and type(r.get(field)) is int for r in rows))
        require(all(set(r) == set(manifest["fields"]) for r in rows)
                and all(sum(r[k] for r in rows) == value for k, value in manifest["totals"].items()))
        if dataset == ERP:
            require(all(r.get("channel") == manifest["query"]["channel"] for r in rows))
        amounts[field] = {r["date"]: r[field] for r in rows}
        require(sorted(amounts[field]) == dates(manifest["query"])
                and sum(amounts[field].values()) == manifest["totals"][field], "键覆盖或合计不一致")
    aligned = [{"date": day, **{k: v[day] for k, v in amounts.items()}} for day in dates(manifest["query"])]
    promotion = pair[AD][0]
    basis = promotion["promotionBasis"]
    return {**({"erpChannel": pair[ERP][0]["query"]["channel"]} if erp else {}),
            "sourceRevisions": {k: m["domainRevisions"][0] for k, (m, _) in pair.items()},
            "asOf": {k: m["dataCutoffDate"] for k, (m, _) in pair.items()},
            "promotionBasis": basis, "storeLevel": promotion.get("storeLevel"),
            "matchedDays": len(aligned), "alignedSha256": digest(aligned),
            "totals": {k: sum(v.values()) for k, v in amounts.items()}, "scope": dict(zip(KEY+PERIOD, baseline)),
            "basis": "ERP 单渠道发货日净销售额与全店推广花费按日并列（人民币分）。各自版本独立，不能据此分摊费用或认定归因。" if erp else
                     "商品成交按 SPU，推广费率分母按京东 SKU、天猫 SPU。金额均为人民币分，不能替代 ERP 净销售额。"}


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
        visible = options.get("items", []) if isinstance(options, dict) else []
        if not isinstance(visible, list):
            visible = []
        applied = data.get("filtersApplied") or {}
        codes = applied.get("productCodes") if isinstance(applied, dict) else None
        if not isinstance(codes, list):
            codes = []
        queries = args.get("productQueries", [])
        categories = args.get("categories", [])
        if not isinstance(queries, list) or not isinstance(categories, list):
            return {**result, "data": {"status": "invalid_filters"}}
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
    if not isinstance(cutoff, str) or not cutoff:
        status = "cutoff_unknown"
    elif isinstance(args.get("endDate"), str) and args["endDate"] > cutoff:
        status = "date_not_covered"
    elif current.get("lineCount") == 0:
        status = "no_records"
    definitions = {}
    for key, label in (("grossSalesCents", "正向销售额"), ("refundAmountCents", "退款金额（绝对值）"),
                       ("netSalesExcludingAccessoriesCents", "净销售额（剔除配件）"),
                       ("netSalesCents", "净销售额（已扣退款）"), ("netQuantity", "净数量"),
                       ("grossProfitCents", "订单毛利（导入毛利合计）"), ("costAmountCents", "货品成本")):
        if type(current.get(key)) is int:
            definitions[key] = dict(name=label, grain="销售明细", definitionVersion=METRIC_VERSION,
                                    unit="件" if key == "netQuantity" else "CNY_cents",
                                    additiveDimensions=["日期", "渠道", "店铺"], numerator=key, denominator=None,
                                    zeroPolicy="observed_only")
    checked = aggregate(current, "所选期间") if status == "observed" else {}
    # Domain dashboards can use zero as a display fallback for a zero
    # denominator. Do not send that fallback as an observed rate to Codex.
    values = {**current, **{k: None for k, v in checked.items() if k in current and v["value"] is None}}
    data = {**data, ("summary" if is_category else "current"): values}
    return {**result, "data": {**data, "metricBasis": {"status": status, "timezone": "Asia/Shanghai",
            "definitions": definitions, "ratios": {k: v for k, v in checked.items() if k in current},
            "currencyScale": 100}}}
