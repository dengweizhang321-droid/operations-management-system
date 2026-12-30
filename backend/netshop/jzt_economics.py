"""Stage 3-C: Breakeven ROI & max CPC economics from fee ratios & ERP cost history."""
from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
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

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import NetshopRow


logger = logging.getLogger(__name__)

COST_LOOKUP_BATCH = 500
TIERS = ("brand", "hot", "potential", "longtail")
DEFAULT_TIER_MULTIPLIERS = {
    "brand": Decimal("1.00"),
    "hot": Decimal("1.10"),
    "potential": Decimal("1.20"),
    "longtail": Decimal("1.35"),
}
_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")


@dataclass
class SkuEconomics:
    sku_id: str
    product_code: str | None = None
    sale_price_cents: int | None = None
    cost_cents: int | None = None
    variable_fee_rate: Decimal = Decimal("0")
    fixed_fee_rate: Decimal = Decimal("0")
    be_roi_marginal: Decimal | None = None
    be_roi_full: Decimal | None = None
    no_profit_marginal: bool = False
    no_profit_full: bool = False
    economics_source: str = "unknown"
    missing: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        out = asdict(self)
        for k, v in list(out.items()):
            if isinstance(v, Decimal):
                out[k] = float(v)
        return out


def _dec(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def breakeven(
    *,
    to_hand_price,
    cost,
    revenue=None,
    variable_fee_rate=Decimal("0"),
    fixed_fee_rate=None,
    min_profit_ratio=Decimal("0"),
) -> tuple[Decimal | None, Decimal | None, bool, bool]:
    """Compute marginal and full breakeven ROI (ported from colleague jzt/economics.py)."""
    price = _dec(to_hand_price)
    cost_d = _dec(cost)
    rev = _dec(revenue) if revenue is not None else price
    var = _dec(variable_fee_rate)
    fixed = _dec(fixed_fee_rate)
    ratio = _dec(min_profit_ratio) or Decimal("0")
    if price is None or cost_d is None or rev is None or var is None or price <= 0:
        return None, None, False, False

    floor = price * ratio
    pi_var = rev * (Decimal("1") - var) - cost_d
    no_var = pi_var <= floor
    be_var = None if no_var else (price / pi_var).quantize(_Q4, rounding=ROUND_HALF_UP)

    be_full: Decimal | None = None
    no_full = False
    if fixed is not None:
        pi_full = rev * (Decimal("1") - var - fixed) - cost_d
        no_full = pi_full <= floor
        be_full = None if no_full else (price / pi_full).quantize(_Q4, rounding=ROUND_HALF_UP)
    return be_var, be_full, no_var, no_full


def target_roi(
    be_roi_marginal,
    *,
    tier: str = "potential",
    multiplier=None,
    min_target_roi=Decimal("1.50"),
) -> Decimal | None:
    if tier not in TIERS:
        raise ValueError(f"层级 {tier!r} 无效，可选：{TIERS}")
    be = _dec(be_roi_marginal)
    if be is None:
        return None
    mult = _dec(multiplier) if multiplier is not None else DEFAULT_TIER_MULTIPLIERS[tier]
    if mult is None or mult <= 0:
        raise ValueError("目标 ROI 倍数必须大于 0")
    floor = _dec(min_target_roi) or Decimal("0")
    return max(be * mult, floor).quantize(_Q4, rounding=ROUND_HALF_UP)


def max_cpc_cents(pred_cvr, aov_cents: int, target_roi_val) -> int | None:
    """Compute max CPC ceiling in cents (integer floored): floor(cvr * aov_cents / target_roi)."""
    cvr = _dec(pred_cvr)
    roi = _dec(target_roi_val)
    if cvr is None or roi is None or roi <= 0 or aov_cents <= 0 or cvr < 0:
        return None
    raw = (cvr * Decimal(int(aov_cents)) / roi).quantize(Decimal("1"), rounding=ROUND_DOWN)
    return int(raw)


def max_cpc_yuan(pred_cvr, aov_yuan, target_roi_val) -> Decimal | None:
    cvr = _dec(pred_cvr)
    aov = _dec(aov_yuan)
    roi = _dec(target_roi_val)
    if None in (cvr, aov, roi) or roi <= 0 or aov <= 0 or cvr < 0:
        return None
    return (cvr * aov / roi).quantize(_Q2, rounding=ROUND_DOWN)


def _erp_reader_base_url() -> str:
    raw = (
        os.getenv("TERUISI_DJANGO_ERP_REFERENCE_READER_BASE_URL", "").strip()
        or "http://127.0.0.1:8091"
    ).rstrip("/")
    parsed = urllib.parse.urlsplit(raw)
    if (
        parsed.scheme != "http"
        or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("ERP读取服务地址必须为本机回环 HTTP 地址")
    return raw


def _signed_erp_headers(method: str, path: str, query: str, body: bytes) -> dict[str, str] | None:
    secret = os.getenv("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        return None
    envelope = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "email": "netshop-jzt-economics@local.system",
                    "displayName": "京准通经济模型系统服务",
                    "role": "admin",
                    "scope": None,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    stamp = str(int(time.time()))
    req_id = f"ns-jzt-econ-{uuid.uuid4().hex[:16]}"
    body_sha = hashlib.sha256(body).hexdigest()
    canonical = "\n".join(["v1", stamp, req_id, method.upper(), path, query, body_sha, envelope])
    sig = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {
        "Accept": "application/json",
        "X-Teruisi-Timestamp": stamp,
        "X-Teruisi-Request-Id": req_id,
        "X-Teruisi-Content-SHA256": body_sha,
        "X-Teruisi-Principal": envelope,
        "X-Teruisi-Signature": f"v1={sig}",
    }
    if body:
        headers["Content-Type"] = "application/json; charset=utf-8"
    return headers


def _lookup_erp_unit_cost_cents_http(product_codes: list[str], as_of: date) -> tuple[dict[str, int], bool, set[str]]:
    """Query erp_reference.reader:8091 (/cost-history/lookup, else /api/ai/dataset-records).

    Returns ``(costs, reached, failed)``. A code in ``failed`` was not looked up at all, which is not
    the same as having no cost on record.
    """
    clean_codes = list(dict.fromkeys(c for c in product_codes if c))
    try:
        base_url = _erp_reader_base_url()
    except ValueError:
        return {}, False, set(clean_codes)

    # 1) Prefer dedicated /api/erp-reference/cost-history/lookup if exposed on erp_reference.reader:8091
    lookup_path = "/api/erp-reference/cost-history/lookup"
    costs: dict[str, int] = {}
    failed: set[str] = set()
    reached = False
    for offset in range(0, len(clean_codes), COST_LOOKUP_BATCH):
        batch = clean_codes[offset : offset + COST_LOOKUP_BATCH]
        body_lookup = json.dumps(
            {"productCodes": batch, "targetDate": as_of.isoformat()},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        headers_lookup = _signed_erp_headers("POST", lookup_path, "", body_lookup)
        if not headers_lookup:
            return {}, False, set(clean_codes)
        try:
            req = urllib.request.Request(f"{base_url}{lookup_path}", data=body_lookup, headers=headers_lookup, method="POST")
            with urllib.request.urlopen(req, timeout=6) as resp:
                parsed = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8") or "{}")
            reached = True
        except urllib.error.HTTPError as err:
            if err.code in {404, 405}:  # this reader does not expose the lookup route
                return _lookup_erp_cost_dataset_records(base_url, clean_codes, as_of)
            logger.warning("ERP cost lookup failed with HTTP %s for %s codes", err.code, len(batch))
            reached = True
            failed.update(batch)
            continue
        except (OSError, ValueError, urllib.error.URLError):
            logger.warning("ERP cost lookup unreachable for %s codes", len(batch), exc_info=True)
            failed.update(batch)
            continue
        found = _costs_from_lookup(parsed)
        if found is None:
            logger.warning("ERP cost lookup returned an unexpected body for %s codes", len(batch))
            failed.update(batch)
        else:
            costs.update(found)
    return costs, reached, failed


def _parse_non_negative_cents(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _costs_from_lookup(parsed: object) -> dict[str, int] | None:
    if not isinstance(parsed, dict):
        return None
    costs_raw = parsed.get("costs") if isinstance(parsed.get("costs"), dict) else parsed.get("items")
    if isinstance(costs_raw, dict):
        out: dict[str, int] = {}
        for k, v in costs_raw.items():
            if v is None:
                continue
            if isinstance(v, dict):
                if "unitCostCents" not in v:
                    return None
                cents = _parse_non_negative_cents(v["unitCostCents"])
            else:
                cents = _parse_non_negative_cents(v)
            if cents is None:
                return None
            out[str(k)] = cents
        return out
    if isinstance(costs_raw, list):
        out = {}
        for row in costs_raw:
            if not isinstance(row, dict):
                return None
            pcode = row.get("productCode")
            if not isinstance(pcode, str) or not pcode.strip() or "unitCostCents" not in row:
                return None
            cents = _parse_non_negative_cents(row["unitCostCents"])
            if cents is None:
                return None
            out[pcode.strip()] = cents
        return out
    return None


def _lookup_erp_cost_dataset_records(
    base_url: str, clean_codes: list[str], as_of: date,
) -> tuple[dict[str, int], bool, set[str]]:
    # 2) Fallback to dataset-records on erp_reference.reader:8091 for rows_erp_product_cost_history
    ds_path = "/api/ai/dataset-records"
    as_of_str = as_of.isoformat()
    best_by_code: dict[str, tuple[str, int]] = {}
    failed: set[str] = set()
    reached = False
    for offset in range(0, len(clean_codes), 50):
        chunk = clean_codes[offset : offset + 50]
        cursor: str | None = None
        for _page in range(20):
            q_obj: dict[str, object] = {
                "columns": ["product_code", "effective_from", "effective_to", "unit_cost_cents"],
                "filters": [
                    {"field": "product_code", "op": "in", "value": chunk},
                    {"field": "effective_from", "op": "lte", "value": as_of_str},
                ],
                "pageSize": 100,
            }
            if cursor:
                q_obj["cursor"] = cursor
            ds_body = json.dumps(
                {"dataset": "rows_erp_product_cost_history", "query": q_obj},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            ds_headers = _signed_erp_headers("POST", ds_path, "", ds_body)
            if not ds_headers:
                return {}, reached, set(clean_codes)
            try:
                req = urllib.request.Request(f"{base_url}{ds_path}", data=ds_body, headers=ds_headers, method="POST")
                with urllib.request.urlopen(req, timeout=6) as resp:
                    parsed = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8") or "{}")
                reached = True
            except (OSError, ValueError, urllib.error.URLError):
                logger.warning("ERP cost dataset read failed for %s codes", len(chunk), exc_info=True)
                failed.update(chunk)
                break
            rows = parsed.get("rows") if isinstance(parsed, dict) else None
            if not isinstance(rows, list):
                failed.update(chunk)
                break
            chunk_malformed = False
            for row in rows:
                if not isinstance(row, dict):
                    chunk_malformed = True
                    break
                code = str(row.get("product_code") or "").strip()
                eff_from = str(row.get("effective_from") or "")[:10]
                eff_to = row.get("effective_to")
                if not code or not eff_from:
                    continue
                if eff_to is not None and str(eff_to)[:10] and str(eff_to)[:10] < as_of_str:
                    continue
                unit_cost = row.get("unit_cost_cents")
                if unit_cost is None:
                    continue
                parsed_cents = _parse_non_negative_cents(unit_cost)
                if parsed_cents is None:
                    logger.warning("ERP cost dataset returned invalid unit_cost_cents for %s", code)
                    chunk_malformed = True
                    break
                prev = best_by_code.get(code)
                if prev is None or eff_from > prev[0]:
                    best_by_code[code] = (eff_from, parsed_cents)
            if chunk_malformed:
                failed.update(chunk)
                break
            if not parsed.get("hasMore"):
                break
            cursor = parsed.get("nextCursor") if isinstance(parsed.get("nextCursor"), str) else None
            if not cursor:
                break
    return {k: v[1] for k, v in best_by_code.items() if k not in failed}, reached, failed


def _lookup_erp_unit_cost_cents(product_codes: list[str], as_of: date) -> tuple[dict[str, int], set[str]]:
    """Read effective historical cost from erp_reference.reader:8091 (strictly no cross-role ORM in split PG).

    Returns ``(costs, failed)``; ``failed`` codes could not be looked up.
    """
    if not product_codes:
        return {}, set()
    role = getattr(settings, "DJANGO_PROCESS_ROLE", "development")
    if role != "development":
        costs, _reached, failed = _lookup_erp_unit_cost_cents_http(product_codes, as_of)
        return costs, failed

    if os.getenv("TERUISI_DJANGO_ERP_REFERENCE_READER_BASE_URL", "").strip():
        costs, reached, failed = _lookup_erp_unit_cost_cents_http(product_codes, as_of)
        if reached:
            return costs, failed

    # Single-DB development fallback wrapped in a savepoint so failed SQL never poisons outer atomic()!
    try:
        from erp_reference.cost_history import resolve_effective_costs_with_combo_bom

        with transaction.atomic():
            resolved = resolve_effective_costs_with_combo_bom(product_codes, as_of)
        costs: dict[str, int] = {}
        for code, item in resolved.items():
            raw_cents = item.get("unitCostCents") if isinstance(item, dict) else None
            cents = _parse_non_negative_cents(raw_cents)
            if cents is not None:
                costs[code] = cents
        return costs, set()
    except Exception:
        logger.warning("ERP cost history read failed", exc_info=True)
        return {}, set(product_codes)


def sku_economics(
    shop_name: str,
    sku_ids: list[str],
    *,
    as_of: date | None = None,
    variable_fee_rate=Decimal("0.08"),
    fixed_fee_rate=Decimal("0.05"),
    min_profit_ratio=Decimal("0"),
    platform: str = "京东",
) -> dict[str, SkuEconomics]:
    as_of = as_of or timezone.localdate()
    var_d = _dec(variable_fee_rate) or Decimal("0")
    fixed_d = _dec(fixed_fee_rate)
    clean_skus = list(dict.fromkeys(str(s).strip() for s in sku_ids if str(s).strip()))
    if not clean_skus:
        return {}

    master_rows = (
        NetshopRow.objects.filter(
            platform=platform,
            shop_name=shop_name,
            source="jd_product_master",
            sku_id__in=clean_skus,
        )
        .order_by("sku_id", "-snapshot_date", "-id")
        .values("sku_id", "product_code", "price_cents", "raw_json")
    )
    by_sku: dict[str, dict[str, object]] = {}
    for r in master_rows:
        sid = str(r["sku_id"])
        if sid not in by_sku:
            by_sku[sid] = r

    product_codes = []
    for sid, r in by_sku.items():
        raw = r.get("raw_json") if isinstance(r.get("raw_json"), dict) else {}
        merchant = str(raw.get("商家SKU") or "").strip()
        if merchant == "--":
            merchant = ""
        sku_mc = str(raw.get("SKU商家编码") or "").strip()
        if sku_mc == "--":
            sku_mc = ""
        fallback = str(r.get("product_code") or "").strip()
        if fallback == "--":
            fallback = ""
        code = merchant or sku_mc or fallback
        if code:
            product_codes.append(code)
            r["_merchant_code"] = code

    cost_map, failed_codes = _lookup_erp_unit_cost_cents(list(dict.fromkeys(product_codes)), as_of)

    out: dict[str, SkuEconomics] = {}
    for sid in clean_skus:
        info = by_sku.get(sid)
        pcode = str(info.get("_merchant_code") or "") if info else None
        price_cents = int(info["price_cents"]) if (info and info.get("price_cents") is not None) else None
        cost_cents = cost_map.get(pcode) if pcode else None
        econ = SkuEconomics(
            sku_id=sid,
            product_code=pcode or None,
            sale_price_cents=price_cents,
            cost_cents=cost_cents,
            variable_fee_rate=var_d,
            fixed_fee_rate=fixed_d or Decimal("0"),
        )
        if price_cents is not None and price_cents > 0 and cost_cents is not None:
            be_var, be_full, no_var, no_full = breakeven(
                to_hand_price=price_cents,
                cost=cost_cents,
                revenue=price_cents,
                variable_fee_rate=var_d,
                fixed_fee_rate=fixed_d,
                min_profit_ratio=min_profit_ratio,
            )
            econ.be_roi_marginal = be_var
            econ.be_roi_full = be_full
            econ.no_profit_marginal = no_var
            econ.no_profit_full = no_full
            econ.economics_source = "erp_cost_history"
        else:
            # 没有成本就算不出保本线，不拿默认毛利率去猜。
            if price_cents is None:
                econ.missing.append("no_price")
            if cost_cents is None:
                econ.missing.append("cost_lookup_failed" if pcode in failed_codes else "no_cost")
        out[sid] = econ
    return out
