"""Exact-channel ERP projections using the registered, audited evidence reader."""
import re

from django.utils import timezone
from business_analysis.contracts import PageReconciler, comparison_periods, coverage, SCHEMA_VERSION
from . import datasets, transport
from .policy import AiError, digest

DATASET = "pi_erp_sales"
TOOL = "get_sales_analysis_records"
REVISION = re.compile(r"[0-9]+:[0-9]+")
METRICS = {
    "netSalesCents": "ERP 净销售额（含退款）", "positiveSalesCents": "正向分摊金额",
    "refundCents": "退款金额（绝对值）", "costCents": "源货品成本",
    "reportedGrossProfitCents": "订单毛利（源报表毛利）", "netQuantity": "净数量",
    "netSalesExcludingAccessoriesCents": "净销售额（剔除配件）",
}


def authorize(principal, selection):
    if principal.role != "admin" or principal.scope is not None or selection is not None:
        raise AiError("ERP 明细仅向未限制范围且未固定单店的管理员开放", "access_denied", 403)


def require(valid):
    if not valid:
        raise AiError("ERP 身份、字段、日期或完整性证明不匹配", "incomplete_dataset", 409)


def validate_query(query):
    for field in ("platform", "shop", "channel"):
        value = query.get(field)
        if (not isinstance(value, str) or not 1 <= len(value) <= 200 or value != value.strip()
                or any(ord(c) < 32 for c in value)):
            raise AiError("ERP 数据集需要精确平台、店铺和渠道")
    try:
        comparison_periods(query["startDate"], query["endDate"])
    except ValueError as error:
        raise AiError("ERP 交接窗口须为连续 1 到 93 天") from error


class Reader:
    def __init__(self, request):
        self.query = request["query"]
        self.metrics = [k for k in request["columns"] if k in METRICS]
        self.verifier = PageReconciler()
        self.revision = None
        self.cutoff = None

    def read(self, args, principal, page_key):
        entries, selected = datasets.visible(principal, "pi_agent")
        if not {TOOL, "get_data_freshness"} <= selected.keys():
            raise AiError("ERP 来源或水位工具不可用", "access_denied", 403)

        def execute(name, arguments):
            response = transport.execute_tool(name, arguments, principal, surface="pi_agent",
                request_id=page_key, policy_digest=digest(entries))
            return datasets._result(response, name)

        freshness = execute("get_data_freshness", {})
        require(freshness)
        page = execute(TOOL, args)
        return {"source": {"tool": TOOL, "domain": "sales"}, "data": page,
                "freshness": freshness, "queriedAt": timezone.now().isoformat()}

    def consume(self, envelope, cursor):
        page = envelope["data"]
        query, verifier = self.query, self.verifier
        periods = comparison_periods(query["startDate"], query["endDate"])
        revision, reference = page["sourceRevision"], page["sourceRef"]
        require(page["source"] == "erp_sales" and page["monetaryUnit"] == "CNY_CENT"
                and page["filters"] == {**query, "periods": periods}
                and REVISION.fullmatch(revision) and self.revision in (None, revision)
                and reference == digest({"schema": SCHEMA_VERSION, "source": "erp_sales",
                                        "query": query, "revision": revision}))
        self.revision = revision
        if cursor is None:
            dates = page["coverage"]
            if not page["items"]:
                raise AiError("所选 ERP 渠道无记录，不能视为零销售", "no_records", 409)
            require(dates == coverage(periods["current"], dates["presentDates"])
                    and dates["status"] == "dates_present" and dates["dataCutoffDate"] == query["endDate"])
            self.cutoff = dates["dataCutoffDate"]
        p = page["pagination"]
        require(type(p["hasMore"]) is bool and p["limit"] == query["limit"]
                and 0 < len(page["items"]) <= query["limit"]
                and (isinstance(p["nextCursor"], str) and 0 < len(p["nextCursor"]) <= 1600
                     if p["hasMore"] else p["nextCursor"] is None))
        verifier.consume(page, request_cursor=cursor)
        totals = verifier.control["typedTotals"]
        require(type(verifier.control["rowCount"]) is int and verifier.control["rowCount"] >= verifier.rows
                and all(type(totals[k]) is int and abs(totals[k]) < 2**53 for k in self.metrics))
        output = []
        for record in page["items"]:
            require((record["platform"], record["shopName"], record["channel"]) ==
                    (query["platform"], query["shop"], query["channel"])
                    and query["startDate"] <= record["date"] <= query["endDate"]
                    and all(type(record["metrics"].get(k)) is int for k in self.metrics))
            # Keep customer, order, product, free text and raw ERP identifiers
            # out of the file and durable page payload.
            output.append({"platform": query["platform"], "shop": query["shop"], "channel": query["channel"],
                "date": record["date"], "id": digest([reference, record["rowId"]]),
                **{k: record["metrics"][k] for k in self.metrics}})
        if verifier.finished:
            verifier.result()
        envelope["dataCutoffDate"] = self.cutoff
        return output, {k: totals[k] for k in self.metrics}, p["hasMore"], p["nextCursor"], verifier.control["rowCount"]
