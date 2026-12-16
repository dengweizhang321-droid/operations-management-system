"""Verified multi-domain snapshot handoff for unscoped admin Codex sessions.

Extends Codex workspace dataset handoff beyond netshop/ERP daily series to
inventory, market, finance, product performance, sales subdivisions, and
netshop SKU attributes — always via existing audited central read tools.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from . import datasets, pi_selection
from .policy import AiError, canonical, digest

SHA = re.compile(r"[0-9a-f]{64}")
METRIC_VERSION = "2026-12-16.1"

DOMAIN_DATASETS: dict[str, dict[str, Any]] = {
    "sales_subdivisions": {"domain": "sales", "grain": "品类细分汇总（含组合装凑套）", "additiveAcrossDates": False},
    "product_subdivision_mapping": {"domain": "sales", "grain": "货品细分映射明细", "additiveAcrossDates": False},
    "netshop_sku_attributes": {"domain": "netshop", "grain": "网店商品SKU/SPU原始属性快照", "additiveAcrossDates": False},
    "inventory_health": {"domain": "inventory", "grain": "库存健康快照（四类仓口径）", "additiveAcrossDates": False},
    "inventory_age": {"domain": "inventory", "grain": "库存库龄快照明细", "additiveAcrossDates": False},
    "inventory_inbound": {"domain": "inventory", "grain": "全仓入仓监控快照", "additiveAcrossDates": False},
    "inventory_guangdong": {"domain": "inventory", "grain": "广东入仓监控快照", "additiveAcrossDates": False},
    "replenishment_plans": {"domain": "inventory", "grain": "备货计划快照", "additiveAcrossDates": False},
    "market_overview": {"domain": "market", "grain": "市场TOP榜单概览（非行业全量大盘）", "additiveAcrossDates": False},
    "market_brands": {"domain": "market", "grain": "市场TOP榜单品牌份额", "additiveAcrossDates": False},
    "market_price_bands": {"domain": "market", "grain": "市场TOP榜单正式价格带", "additiveAcrossDates": False},
    "market_sku_trend": {"domain": "market", "grain": "市场TOP榜单SKU月度趋势", "additiveAcrossDates": False},
    "finance_analysis": {"domain": "finance", "grain": "财务月度收支分析", "additiveAcrossDates": False},
    "finance_targets": {"domain": "finance", "grain": "财务经营目标", "additiveAcrossDates": False},
    "product_performance": {"domain": "products", "grain": "商品经营表现与快递费率汇总", "additiveAcrossDates": False},
}


def is_domain_dataset(dataset: object) -> bool:
    return isinstance(dataset, str) and dataset in DOMAIN_DATASETS


def authorize(principal, selection) -> None:
    if principal.role != "admin" or principal.scope is not None or selection is not None:
        raise AiError("跨业务域数据集交接仅向未限制范围且未固定单店的管理员开放", "access_denied", 403)


def require(ok: object, message: str = "跨业务域数据集交接凭证不完整", code: str = "incomplete_dataset") -> None:
    if not ok:
        raise AiError(message, code, 409)


def validate_request(dataset: str, collection: str, query: object, columns: object) -> list[str]:
    if dataset not in DOMAIN_DATASETS:
        raise AiError("不支持的跨业务域数据集", "access_denied", 403)
    if collection != "snapshot":
        raise AiError("跨业务域数据集交接 collection 必须为 snapshot")
    if columns is not None:
        raise AiError("跨业务域快照交接不支持自定义 columns 裁剪")
    if not isinstance(query, dict):
        raise AiError("queryJson 必须是有效 JSON 对象")
    return ["snapshot"]


def build_snapshot(dataset: str, request: dict[str, Any], envelope: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    spec = DOMAIN_DATASETS[dataset]
    data = envelope.get("data")
    require(isinstance(data, dict), "数据集来源返回无效对象")
    source_meta = envelope.get("source") or {}
    revision = data.get("sourceRevision") or data.get("revision") or data.get("domainRevision")
    revisions = [revision] if revision is not None else []
    cutoff = envelope.get("dataCutoffDate") or data.get("dataCutoffDate")
    payload_obj = {
        "dataset": dataset,
        "snapshotMode": "domain_snapshot",
        "source": source_meta,
        "query": request["query"],
        "dataCutoffDate": cutoff,
        "queriedAt": envelope.get("queriedAt"),
        "freshness": envelope.get("freshness"),
        "data": data,
    }
    raw = canonical(payload_obj).encode("utf-8")
    row_count = 1
    for list_key in ("items", "rows", "results", "records"):
        if isinstance(data.get(list_key), list):
            row_count = len(data[list_key])
            break
    manifest = {
        "schemaVersion": 1,
        "snapshotMode": "domain_snapshot",
        "dataset": dataset,
        "query": request["query"],
        "collection": "snapshot",
        "fields": ["snapshot"],
        "metricVersion": METRIC_VERSION,
        "grain": spec["grain"],
        "additiveAcrossDates": spec["additiveAcrossDates"],
        "sourceDomain": source_meta.get("domain", spec["domain"]),
        "sourceTool": source_meta.get("tool", datasets.DATASETS[dataset][0]),
        "domainRevisions": revisions,
        "dataCutoffDate": cutoff,
        "asOf": cutoff,
        "queriedAt": envelope.get("queriedAt"),
        "freshnessSha256": digest(envelope.get("freshness")),
        "rows": row_count,
        "pages": 1,
        "complete": True,
        "truncated": bool(data.get("truncated", False)),
        "warnings": [],
        "timezone": "Asia/Shanghai",
        "querySha256": digest(request),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    return raw, manifest


def verify_receipt(row, file, op) -> dict[str, Any]:
    m = json.loads(row.manifest_json)
    req = json.loads(row.query_json)
    file_manifest = json.loads(file.manifest_json)
    dataset = req.get("dataset")
    require(is_domain_dataset(dataset), "跨业务域数据集标识无效")
    require(op.actor_role == "admin" and op.scope_json == "null" and pi_selection.for_operation(op) is None)
    require(
        req.get("codexReference") is True
        and req.get("collection") == "snapshot"
        and m.get("snapshotMode") == "domain_snapshot"
        and m.get("dataset") == dataset
        and m.get("collection") == "snapshot"
        and m.get("query") == req.get("query")
        and m.get("metricVersion") == METRIC_VERSION
        and m.get("timezone") == "Asia/Shanghai"
        and m.get("complete") is True
        and m.get("warnings") == []
        and m.get("querySha256") == row.request_digest == digest(req)
        and SHA.fullmatch(m.get("sha256", ""))
        and m.get("sha256") == file.sha256
        and file.mime_type == "application/json"
        and file_manifest.get("sizeBytes") == file.size_bytes
        and row.status == "succeeded"
        and row.operation_id == op.pk
        and op.kind == "prompt"
        and file.operation_id == op.id
        and file.session_id == op.session_id
        and file.owner_email == op.session.owner_email
        and file.scope_json == op.scope_json
        and file.generation == op.generation
        and file.direction == "export"
        and file.id == row.file_id
        and all(file_manifest.get(k) == v for k, v in m.items())
    )
    return m
