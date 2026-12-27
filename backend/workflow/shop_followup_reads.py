"""单店异常跟进的跨模块取数：网店、销售、库存都走各自的签名只读接口，不直接读别人的表。

在数据库事务外调用。读不到的来源返回 ``None``，由规则记为缺数。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, timedelta

from .autoimport_daily_gap import _reader_base

logger = logging.getLogger(__name__)

REQUEST_SECONDS = 30
TOTAL_SECONDS = 100
INVENTORY_SECONDS = 25
COMPETITOR_SECONDS = 10
INVENTORY_FIELDS = (
    "productCode", "productName", "availableQuantity", "turnoverDays", "leadDays", "autoRisk", "riskOverride",
    "replenishmentPlanStatus", "replenishmentQuantity", "latestReplenishmentOrderDate", "outbound30dQuantity",
)


def _signed_get(domain: str, path: str, query: dict, principal, deadline: float) -> dict:
    secret = os.getenv("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        raise RuntimeError("TERUISI_DJANGO_INTERNAL_SECRET 未安全配置")
    remaining = deadline - time.monotonic()
    if remaining <= 1:
        raise TimeoutError("取数超过总时限")
    encoded_query = urllib.parse.urlencode(query)
    encoded = base64.urlsafe_b64encode(json.dumps(
        {"email": principal.email, "displayName": principal.display_name, "role": principal.role,
         "scope": principal.scope},
        ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    stamp, request_id = str(int(time.time())), f"shop-followup-{uuid.uuid4().hex}"
    body_hash = hashlib.sha256(b"").hexdigest()
    signed = "\n".join(["v1", stamp, request_id, "GET", path, encoded_query, body_hash, encoded])
    signature = hmac.new(secret.encode("utf-8"), signed.encode("utf-8"), hashlib.sha256).hexdigest()
    request = urllib.request.Request(f"{_reader_base(domain)}{path}?{encoded_query}", method="GET", headers={
        "Accept": "application/json", "X-Teruisi-Timestamp": stamp, "X-Teruisi-Request-Id": request_id,
        "X-Teruisi-Content-SHA256": body_hash, "X-Teruisi-Principal": encoded,
        "X-Teruisi-Signature": f"v1={signature}",
    })
    with urllib.request.urlopen(request, timeout=min(REQUEST_SECONDS, remaining)) as response:
        payload = json.loads(response.read(16 * 1024 * 1024).decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("读取服务返回了非对象响应")
    return payload


def netshop(shop: dict, as_of: date, principal, deadline: float) -> dict:
    return _signed_get("netshop", "/api/netshop/shop-followup-facts",
                       {"platform": shop["platform"], "shopName": shop["shopName"], "asOf": as_of.isoformat()},
                       principal, deadline)


def sales(shop: dict, as_of: date, top: int, principal, deadline: float) -> dict:
    query = {"platform": shop["platform"], "shopName": shop["erpShopName"], "channel": shop["erpChannel"],
             "asOf": as_of.isoformat(), "top": top}
    if shop["platform"] == "天猫":  # 天猫商品对不到货品编码，缺货用发过货的货品对。
        query["products"] = 1
    return _signed_get("sales", "/api/sales/shop-followup-facts", query, principal, deadline)


def inventory(principal, deadline: float) -> dict:
    """All monitor pages of one data version; a page that moved restarts once, then fails."""
    for _attempt in range(2):
        items, page, first, consistent = [], 1, None, True
        while True:
            try:
                payload = _signed_get("inventory", "/api/inventory/guangdong-monitor",
                                      {"page": page, "pageSize": 100}, principal, deadline)
            except urllib.error.HTTPError as error:
                if error.code != 409:  # 409 是翻页途中数据变了，按版本变化整轮重来。
                    raise
                consistent = False
                break
            first = first or payload
            if (payload.get("version"), payload.get("sourceSnapshot")) != (first.get("version"), first.get("sourceSnapshot")):
                consistent = False
                break
            items.extend({key: item.get(key) for key in INVENTORY_FIELDS} for item in payload["items"])
            pages = int(payload["pagination"]["totalPages"])
            if page >= pages:
                break
            if page >= 20:
                raise ValueError("监控清单超过读取上限")
            page += 1
        if consistent:
            return {"sync": first.get("sync") or {}, "version": first.get("version"),
                    "sourceSnapshot": first.get("sourceSnapshot"), "items": items}
    raise ValueError("读取过程中库存数据版本变化")


def finance(query: dict, principal, deadline: float) -> dict:
    """财报分析（和财报页同一个接口）。"""
    return _signed_get("finance", "/api/finance/analysis", query, principal, deadline)


def jzt_facts(shop_name: str, as_of: date, principal, deadline: float) -> dict:
    return _signed_get("netshop", "/api/netshop/jzt-advice-facts",
                       {"shopName": shop_name, "asOf": as_of.isoformat()}, principal, deadline)


def competitors(as_of: date, principal, deadline: float) -> dict:
    """竞品对标组的周比较结果（和市场页“运行哨兵预览”同一个接口）。"""
    return _signed_get("market", "/api/market/benchmark-groups",
                       {"action": "sentinel", "asOfDate": (as_of + timedelta(days=1)).isoformat()},
                       principal, deadline)


def read_all(shops: list, as_of: date, top: int, principal) -> dict:
    """``{storeKey: {"netshop", "sales", "inventory", "competitors"}}``; a failed source is ``None``."""
    deadline = time.monotonic() + TOTAL_SECONDS

    def safe(label: str, loader):
        try:
            return loader()
        except Exception:
            logger.warning("shop followup read failed: %s", label, exc_info=True)
            return None

    stock = safe("inventory", lambda: inventory(principal, min(deadline, time.monotonic() + INVENTORY_SECONDS)))
    rivals = safe("competitors", lambda: competitors(
        as_of, principal, min(deadline, time.monotonic() + COMPETITOR_SECONDS)))
    result = {}
    for index, shop in enumerate(shops):
        # 每家店最多用“剩余时间 ÷ 剩余店数”，前面省下的留给后面；一家慢不挤掉别家。
        now = time.monotonic()
        limit = now + (deadline - now) / (len(shops) - index)
        result[shop["storeKey"]] = {
            "netshop": safe("netshop", lambda: netshop(shop, as_of, principal, limit)),
            "sales": safe("sales", lambda: sales(shop, as_of, top, principal, limit)),
            "inventory": stock,
            "competitors": rivals,
        }
    return result
