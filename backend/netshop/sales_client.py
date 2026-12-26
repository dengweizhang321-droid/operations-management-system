from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Sequence

from sales.auth import Principal, principal_claims

from .errors import NetshopApiError


SALES_CONSUMER_PATH = "/api/sales/consumers/query"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# The sales reader publishes the authoritative pair
# ``<sales revision>:<ERP reference revision>``.  Keep this separate from the
# netshop reader's own ``<revision>:<digest prefix>`` response contract.
REVISION_RE = re.compile(r"^\d+:\d+$")
CONTROLLED_JD_ALIASES = {
    "志高商用设备旗舰店": (
        "志高商用设备旗舰店（亿用）",
        "京东-志高商用设备旗舰店（亿用）",
    ),
    "志高商用厨电旗舰店": (
        "志高商用厨电旗舰店",
        "京东-志高商用厨电旗舰店",
    ),
    "志高切肉机旗舰店": (
        "志高切肉机旗舰店（志高迈德豪）",
        "京东-志高切肉机旗舰店（志高迈德豪）",
    ),
    "志高商用洗碗机旗舰店": (
        "志高商用洗碗机旗舰店（志高炊之王）",
        "京东-志高商用洗碗机旗舰店（志高炊之王）",
    ),
}


def _unavailable() -> NetshopApiError:
    return NetshopApiError(
        "Django 销售读取服务暂时不可用",
        code="service_unavailable",
        status=503,
    )


def _base_url() -> str:
    value = (
        os.getenv("TERUISI_DJANGO_SALES_READER_BASE_URL", "").strip()
        or os.getenv("TERUISI_DJANGO_SALES_BASE_URL", "").strip()
        or "http://127.0.0.1:8001"
    )
    parsed = urllib.parse.urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise _unavailable()
    if parsed.scheme == "http" and (parsed.hostname or "").lower() not in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        raise _unavailable()
    return value.rstrip("/")


def _principal_envelope(principal: Principal) -> str:
    raw = json.dumps(
        principal_claims(principal),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def read_sales_consumer(
    principal: Principal, payload: dict[str, object], *, deadline: float | None = None
) -> tuple[dict[str, object], str]:
    def remaining_timeout():
        if deadline is None:
            return 8
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or (isinstance(deadline, int) and abs(deadline) > 9_007_199_254_740_991) or not math.isfinite(deadline):
            raise NetshopApiError("内部销售读取期限无效")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NetshopApiError("销售读取共同期限已耗尽", code="source_not_ready", status=503)
        return min(8, remaining)
    remaining_timeout()
    response_limit = min(MAX_RESPONSE_BYTES, 2 * 1024 * 1024) if payload.get("operation") == "netshop_periods_v1" else MAX_RESPONSE_BYTES
    secret = os.getenv("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        raise _unavailable()
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if not body or len(body) > 512 * 1024:
        raise _unavailable()
    digest = hashlib.sha256(body).hexdigest()
    timestamp = str(int(time.time()))
    request_id = str(uuid.uuid4())
    envelope = _principal_envelope(principal)
    canonical = "\n".join(
        [
            "v1",
            timestamp,
            request_id,
            "POST",
            SALES_CONSUMER_PATH,
            "",
            digest,
            envelope,
        ]
    )
    signature = hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    request = urllib.request.Request(
        f"{_base_url()}{SALES_CONSUMER_PATH}",
        data=body,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
            "X-Teruisi-Content-SHA256": digest,
            "X-Teruisi-Principal": envelope,
            "X-Teruisi-Request-Id": request_id,
            "X-Teruisi-Signature": f"v1={signature}",
            "X-Teruisi-Timestamp": timestamp,
        },
    )
    try:
        if payload.get("operation") == "netshop_periods_v1" and deadline is not None:
            from .bounded_consumer_http import open_bounded_consumer_request
            response_context = open_bounded_consumer_request(request, deadline=deadline, timeout_cap=8)
        else:
            response_context = urllib.request.urlopen(request, timeout=remaining_timeout())
        with response_context as response:
            remaining_timeout()
            declared = response.headers.get("Content-Length")
            if declared and int(declared) > response_limit:
                raise _unavailable()
            if deadline is None:
                raw = response.read(response_limit + 1)
            else:
                chunks, total = [], 0
                reader = getattr(response, "read1", None) or response.read
                while True:
                    timeout = remaining_timeout()
                    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
                    if sock is not None:
                        sock.settimeout(timeout)
                    chunk = reader(min(32768, response_limit + 1 - total))
                    remaining_timeout()
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > response_limit:
                        raise _unavailable()
                raw = b"".join(chunks)
            if len(raw) > response_limit:
                raise _unavailable()
            remaining_timeout()
            content_type = response.headers.get("Content-Type", "")
            revision = response.headers.get("X-Sales-Data-Revision", "")
            if not re.match(r"^application/(?:json|[a-z0-9.+-]+\+json)(?:\s*;|$)", content_type, re.I):
                raise _unavailable()
            if not REVISION_RE.fullmatch(revision):
                raise _unavailable()
            value = json.loads(raw.decode("utf-8"))
            remaining_timeout()
    except urllib.error.HTTPError as error:
        if error.code in {401, 403}:
            raise NetshopApiError(
                "当前账号无权读取销售数据",
                code="access_denied",
                status=error.code,
            ) from None
        if error.code == 409 and payload.get("operation") == "netshop_periods_v1":
            raise NetshopApiError("销售来源版本已变化", code="sales_periods_revision_changed", status=409) from None
        raise _unavailable() from error
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as error:
        raise _unavailable() from error
    if not isinstance(value, dict) or value.get("operation") != payload.get("operation"):
        raise _unavailable()
    data = value.get("data")
    if not isinstance(data, dict):
        raise _unavailable()
    remaining_timeout()
    return data, revision


def sales_alias(platform: str, canonical_shop_name: str) -> dict[str, object]:
    if platform == "京东" and canonical_shop_name in CONTROLLED_JD_ALIASES:
        raw_shop, raw_channel = CONTROLLED_JD_ALIASES[canonical_shop_name]
        return {
            "platform": platform,
            "canonicalShopName": canonical_shop_name,
            "rawShopName": raw_shop,
            "rawChannel": raw_channel,
        }
    return {
        "platform": platform,
        "canonicalShopName": canonical_shop_name,
        "rawShopName": canonical_shop_name,
        "rawChannel": None,
    }


def sales_product_metrics(
    principal: Principal,
    *,
    identities: Sequence[dict[str, str]],
    outlets: Sequence[dict[str, str]],
    start_date: str | None,
    end_exclusive: str | None,
    allowed_channels: list[str] | None,
) -> tuple[dict[tuple[str, str, str], dict[str, object]], dict[str, object], str]:
    resolved_identities: list[dict[str, object]] = []
    for identity in identities:
        code = identity["salesProductCode"].strip()
        if identity["platform"] != "京东" or not code or code == "--":
            continue
        resolved_identities.append(
            {
                **sales_alias(identity["platform"], identity["shopName"]),
                "salesProductCode": code,
            }
        )
    resolved_outlets = [sales_alias(item["platform"], item["shopName"]) for item in outlets if item["platform"] == "京东"]
    data, revision = read_sales_consumer(
        principal,
        {
            "operation": "netshop_product_metrics",
            "identities": resolved_identities if start_date else [],
            "outletScopes": resolved_outlets,
            "startDate": start_date,
            "endDate": end_exclusive,
            "allowedChannels": allowed_channels,
        },
    )
    rows = data.get("rows")
    if not isinstance(rows, list) or not isinstance(data.get("platform"), str):
        raise _unavailable()
    cost_hidden = bool(data.get("costHidden")) or not bool(getattr(principal, "can_view_cost", True))
    mapped: dict[tuple[str, str, str], dict[str, object]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise _unavailable()
        try:
            key = (str(row["platform"]), str(row["shopName"]), str(row["salesProductCode"]))
            values: dict[str, int | None] = {}
            for name in ("grossSalesCents", "refundAmountCents", "netSalesCents", "absoluteQuantity"):
                values[name] = int(row[name])
            for name in ("grossProfitCents", "absoluteCostCents"):
                raw_val = row.get(name)
                if cost_hidden:
                    values[name] = None
                else:
                    values[name] = int(raw_val)
        except (KeyError, TypeError, ValueError) as error:
            raise _unavailable() from error
        if key in mapped or any(value is not None and abs(value) > 9_007_199_254_740_991 for value in values.values()):
            raise _unavailable()
        quantity = int(values["absoluteQuantity"] or 0)
        net = int(values["netSalesCents"] or 0)
        gross_sales = int(values["grossSalesCents"] or 0)
        refund_amount = int(values["refundAmountCents"] or 0)
        abs_cost = values["absoluteCostCents"]
        gross_profit = values["grossProfitCents"]
        mapped[key] = {
            "costPriceCents": None if (cost_hidden or abs_cost is None or quantity <= 0) else abs_cost / quantity,
            "netSalesCents": net,
            "grossMarginRate": None if (cost_hidden or gross_profit is None or net == 0) else gross_profit / net,
            "refundRate": refund_amount / gross_sales if gross_sales > 0 else None,
            "salesMatched": True,
        }
    return mapped, data, revision
