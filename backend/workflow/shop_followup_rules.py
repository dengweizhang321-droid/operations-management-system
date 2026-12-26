"""单店异常跟进的判定规则（纯计算，不访问数据库）。

销售类：某个数据日 ``d`` 的结论只由 ``d`` 往前的两个 7 天窗口决定，所以恢复、漏跑补算和
数据重导后的复核都用数据本身重算，不靠运行次数累加。缺货类没有库存历史，靠前一次检查记录
下来的结论。缺任何一天都不判断，不把缺数当 0。
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .shop_followup_config import same_day_last_year

SHANGHAI = ZoneInfo("Asia/Shanghai")
SALES_KINDS = ("sales_mom", "sales_yoy")
CATCH_UP_DAYS = 7
# 这几种结果表示当天这一项已经看过了，不算缺数。
CHECKED_STATES = ("done", "not_comparable", "not_covered")
NOT_COVERED_LINE = "在卖的货都不在广东仓监控清单里，缺货没查"
LIST_ONLY = "这家店这一项只列数字"
TMALL = "天猫"
# 环比用的全店成交从哪里来；天猫没有全店概况，是各商品相加。
OVERVIEW_LABELS = {"京东": "京东交易概况", TMALL: "天猫商品支付合计"}


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def series(rows: list | None, amount_key: str) -> dict[date, dict]:
    """Days that are usable: an amount imported after that day ended (Beijing time)."""
    result: dict[date, dict] = {}
    for row in rows or []:
        day = date.fromisoformat(row["date"])
        completed = _parse_time(row.get("completedAt"))
        day_end = datetime.combine(day + timedelta(days=1), time(), tzinfo=SHANGHAI)
        if row.get(amount_key) is None or completed is None or completed < day_end:
            continue
        result[day] = {"date": row["date"], "amountCents": int(row[amount_key]),
                       "batchId": row.get("batchId"), "completedAt": row.get("completedAt")}
    return result


def sales_series(facts: dict) -> dict:
    """``facts`` = {"netshop", "sales", "platform"}; an unreadable source is ``None``.

    ``jd`` 是网店侧逐日成交，天猫店也放在这个键里。
    """
    netshop, sales = facts.get("netshop"), facts.get("sales")
    return {
        "jd": None if netshop is None else series(netshop.get("overview"), "amountCents"),
        "erp": None if sales is None else series(sales.get("current"), "positiveCents"),
        "erpPrevious": None if sales is None else series(sales.get("previousYear"), "positiveCents"),
        "erpShopMissing": sales is not None and sales.get("shopFound") is False,
        "label": OVERVIEW_LABELS[facts.get("platform") or "京东"],
    }


def _days(end: date, count: int) -> list[date]:
    return [end - timedelta(days=offset) for offset in range(count - 1, -1, -1)]


def _day_list(days: list[date]) -> str:
    text = "、".join(f"{item.month} 月 {item.day} 日" for item in days[:3])
    return text + (f"等 {len(days)} 天" if len(days) > 3 else "")


def _digest(rows: list[dict]) -> str:
    text = json.dumps([[row["date"], row["amountCents"]] for row in rows])
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _erp_went_quiet(data: dict, day: date) -> bool:
    """吉客云连续 2 天是 0、京东又没有记录说那几天也没生意：多半是吉客云改了店名或渠道名。

    要求京东近 3 天里有一天明确记 0 才当真没卖（订单少的店发货会空两天）；京东的数没到时
    分不清，也按缺数。
    """
    if any(data["erp"][item]["amountCents"] for item in _days(day, 2)):
        return False
    jd = data.get("jd") or {}
    return not any((jd.get(item) or {}).get("amountCents") == 0 for item in _days(day, 3))


def window(kind: str, data: dict, day: date, drop_percent: int) -> dict:
    """``state``: done / missing / not_comparable. ``met`` is only meaningful when done."""
    if kind == "sales_mom":
        current_source, previous_source = data["jd"], data["jd"]
        label = data.get("label") or OVERVIEW_LABELS["京东"]
        current_days = _days(day, 7)
        previous_days = _days(day - timedelta(days=7), 7)
    else:
        current_source, previous_source, label = data["erp"], data["erpPrevious"], "吉客云发货"
        current_days = _days(day, 7)
        # 先换末日，再往前数满 7 天，闰年不会多一天或少一天。
        previous_days = _days(same_day_last_year(day), 7)
    base = {"state": "missing", "dataDate": day.isoformat(), "met": False}
    if kind == "sales_yoy" and data.get("erpShopMissing"):
        return {**base, "missing": ["吉客云里没找到这家店"]}
    if current_source is None or previous_source is None:
        return {**base, "missing": [f"{label}读取失败"]}
    missing = [item for item in current_days if item not in current_source]
    missing += [item for item in previous_days if item not in previous_source]
    if missing:
        missing = sorted(set(missing))
        latest = max(current_source, default=None)
        return {**base, "latestDate": latest.isoformat() if latest else None,
                "missing": [f"{label}缺 {_day_list(missing)}"]}
    if kind == "sales_yoy" and _erp_went_quiet(data, day):
        return {**base, "missing": ["吉客云近几天没有这家店的发货，请核对店名"]}
    current_rows = [current_source[item] for item in current_days]
    previous_rows = [previous_source[item] for item in previous_days]
    current = sum(row["amountCents"] for row in current_rows)
    previous = sum(row["amountCents"] for row in previous_rows)
    result = {
        "state": "done", "dataDate": day.isoformat(), "current": current, "previous": previous,
        "currentStart": current_days[0].isoformat(), "currentEnd": current_days[-1].isoformat(),
        "previousStart": previous_days[0].isoformat(), "previousEnd": previous_days[-1].isoformat(),
        "days": previous_rows + current_rows, "digest": _digest(previous_rows + current_rows), "met": False,
        "dropBp": None,
    }
    if previous <= 0:
        return {**result, "state": "not_comparable"}
    result["dropBp"] = (previous - current) * 10_000 // previous
    result["met"] = current * 100 <= previous * (100 - drop_percent)
    return result


def not_met_streak(kind: str, data: dict, day: date, drop_percent: int) -> int:
    """Consecutive data days back from ``day`` on which the condition did not hold."""
    streak = 0
    while streak < CATCH_UP_DAYS:
        result = window(kind, data, day - timedelta(days=streak), drop_percent)
        if result["state"] != "done" or result["met"]:
            break
        streak += 1
    return streak


def walk(kind: str, data: dict, after: date, day: date, drop_percent: int, recovery_days: int) -> dict:
    """Advance an open issue through every data day since it was last judged (at most 7).

    Returns {"recoveredOn", "lastMet", "lastJudged"}. A missing day neither recovers nor resets.
    """
    outcome = {"recoveredOn": None, "lastMet": None, "lastJudged": None}
    start = max(after + timedelta(days=1), day - timedelta(days=CATCH_UP_DAYS - 1))
    current = start
    while current <= day:
        result = window(kind, data, current, drop_percent)
        if result["state"] == "done":
            outcome["lastJudged"] = current
            if result["met"]:
                outcome["lastMet"] = current
            elif not_met_streak(kind, data, current, drop_percent) >= recovery_days:
                outcome["recoveredOn"] = current
                break
        current += timedelta(days=1)
    return outcome


# ---- 缺货 ----

def has_open_plan(item: dict) -> bool:
    quantity = item.get("replenishmentQuantity")
    return item.get("replenishmentPlanStatus") == "confirmed" and bool(quantity and quantity > 0)


def unknown_reason(item: dict) -> str:
    """为什么判断不了紧不紧急；能判断时为空。"""
    if item.get("availableQuantity") is None:
        return "没有可用库存数"
    # 库存模块缺生产周期或销量时给 unknown，判不了就不能当正常；销量确实是 0 的仍算正常。
    if not item.get("riskOverride") and item.get("autoRisk") == "unknown":
        if item.get("leadDays") is None:
            return "没填生产周期"
        if item.get("outbound30dQuantity") is None:
            return "没有近 30 天出库数"
    return ""


def stock_verdict(item: dict) -> str:
    """no_stock / urgent / planned（紧急但已有在办计划）/ normal / unknown / manual_healthy."""
    # 人工设为“库存健康”表示不再备货（库存总览同样不给补货建议），可用为 0 也不报。
    if item.get("riskOverride") == "healthy":
        return "manual_healthy"
    available = item.get("availableQuantity")
    if available is None:
        return "unknown"
    if available <= 0:
        return "no_stock"
    reason = unknown_reason(item)
    # 不看 risk / statusTag：备货跟进会把它们改成健康。
    if reason or (item.get("riskOverride") or item.get("autoRisk")) == "urgent":
        # 已经有确认的备货计划，就不用再问紧不紧急（也就不需要生产周期）。
        if has_open_plan(item):
            return "planned"
        return "unknown" if reason else "urgent"
    return "normal"


def codes_with(stock: dict, verdict: str) -> list[str]:
    return sorted(code for code, product in (stock.get("products") or {}).items() if product["verdict"] == verdict)


def unknown_codes(stock: dict) -> list[str]:
    return codes_with(stock, "unknown")



def _shipment_gaps(sales: dict | None, data_date: date) -> list[str]:
    if sales is None or "products" not in sales:
        return ["吉客云发货读取失败"]
    if sales.get("shopFound") is False:
        return ["吉客云里没找到这家店"]
    cutoff = sales.get("dataCutoffDate") or ""
    if cutoff <= (data_date - timedelta(days=2)).isoformat():
        return [f"吉客云发货数据只到 {cutoff}" if cutoff else "还没有吉客云发货数据"]
    if not sales["products"]:
        return ["吉客云近 30 天没有这家店的发货，请核对店名"]
    return []


def stock_window(facts: dict, check_date: date, data_date: date, tracked: set[str]) -> dict:
    """广东仓监控清单与在卖的货按货品编码对应；清单外不判断。

    京东用近 30 天有成交 SKU 的商家编码；天猫对不到商家编码，用吉客云这家店近 30 天发过的货。
    ``tracked`` 是已有未结缺货问题的货品编码：断货久了会掉出“有成交”名单，仍须复查。
    """
    netshop, inventory = facts.get("netshop"), facts.get("inventory")
    missing = []
    snapshot = None
    if inventory is None:
        missing.append("广东仓监控读取失败")
    else:
        snapshot = (inventory.get("sync") or {}).get("inventoryAsOf")
        if not snapshot or snapshot < check_date.isoformat():
            missing.append(f"缺 {check_date.month} 月 {check_date.day} 日库存快照（最新 {snapshot or '无'}）")
    covered = []
    tmall = facts.get("platform") == TMALL
    if tmall:
        missing += _shipment_gaps(facts.get("sales"), data_date)
    elif netshop is None:
        missing.append("京东商品数据读取失败")
    else:
        covered = netshop.get("skuDays") or []
        latest = max(covered, default="")
        if not netshop.get("skus") or latest <= (data_date - timedelta(days=2)).isoformat():
            missing.append(f"京东商品成交数据只到 {latest}" if latest else "还没有京东商品成交数据")
        elif not netshop.get("masterSnapshotDate"):
            missing.append("缺京东商品主数据，无法对应货品编码")
    if missing:
        return {"state": "missing", "dataDate": snapshot, "missing": missing, "products": {}, "coverage": None}

    watched = {item["productCode"].strip(): item for item in inventory.get("items") or []}
    # (货品编码, 近 30 天金额, SKU 编号)
    goods = ([(item["productCode"], item["positiveCents30"], None) for item in facts["sales"]["products"]] if tmall
             else [(sku.get("merchantCode"), sku["amount30Cents"], sku["skuId"]) for sku in netshop["skus"]])
    sold: dict[str, list] = {}
    total = 0
    for code, cents, sku_id in goods:
        total += cents
        code = (code or "").strip()
        if code:
            sold.setdefault(code, []).append((cents, sku_id))
    if not (set(sold) & set(watched)) and not tracked:
        return {"state": "not_covered", "dataDate": snapshot, "missing": [], "products": {}, "coverage": None}
    products = {}
    for code in sorted((set(sold) & set(watched)) | tracked):
        item, rows = watched.get(code), sold.get(code, [])
        if item is None:
            products[code] = {"verdict": "removed", "name": ""}
            continue
        products[code] = {
            "verdict": stock_verdict(item), "name": item.get("productName") or code,
            "available": item.get("availableQuantity"), "turnoverDays": item.get("turnoverDays"),
            "leadDays": item.get("leadDays"), "planStatus": item.get("replenishmentPlanStatus"),
            "planQuantity": item.get("replenishmentQuantity"),
            "planOrderDate": item.get("latestReplenishmentOrderDate"),
            "unknownReason": unknown_reason(item),
            "amount30Cents": sum(cents for cents, _sku_id in rows),
            **({"basis": "shipment"} if tmall else
               {"skuCount": len(rows), "skuIds": [sku_id for _cents, sku_id in rows][:10]}),
        }
    # 判断不了的和人工标健康不判断的，都不算覆盖到了。
    judged = {code for code in set(sold) & set(watched)
              if products[code]["verdict"] not in ("unknown", "manual_healthy")}
    matched_rows = [row for code in judged for row in sold[code]]
    matched = sum(cents for cents, _sku_id in matched_rows)
    return {
        "state": "done", "dataDate": snapshot, "missing": [], "products": products,
        "coverage": {"bp": matched * 10_000 // total if total else 0, "skuCount": len(goods),
                     "matchedCodes": len(judged), "matchedSkuCount": len(matched_rows),
                     **({"basis": "shipment"} if tmall else {"days": len(covered)})},
        "version": inventory.get("version"), "sourceSnapshot": inventory.get("sourceSnapshot"),
    }


# ---- 归因 ----

def money(cents: int | None) -> str:
    if cents is None:
        return "无数据"
    yuan = cents / 100
    return f"{yuan / 10_000:.1f} 万" if abs(yuan) >= 10_000 else f"{yuan:,.0f} 元"


def count_text(value: int | None) -> str:
    if value is None:
        return "无数据"
    return f"{value / 10_000:.2f} 万" if value >= 10_000 else f"{value:,}"


def trend(current: float, previous: float) -> str:
    if not previous:
        return "flat" if not current else "up"
    change = (current - previous) / previous
    return "flat" if abs(change) < 0.05 else "up" if change > 0 else "down"


def change_text(current: float, previous: float) -> str:
    if not previous:
        return ""
    change = round((current - previous) * 100 / previous)
    return "持平" if change == 0 else f"{'升' if change > 0 else '降'} {abs(change)}%"


def _cause(identifier: str, label: str, state: str = "ok", **values) -> dict:
    return {"id": identifier, "label": label, "state": state, "trend": values.get("trend", ""),
            "currentText": values.get("current", ""), "previousText": values.get("previous", ""),
            "changeText": values.get("change", ""), "note": values.get("note", ""),
            "lines": values.get("lines", [])}


def build_causes(kind: str, facts: dict, data_date: date, earlier_prices: dict) -> list[dict]:
    """固定顺序：访客、转化率、推广花费、主力商品、竞品（同比再加大单）。缺数照样列出。"""
    netshop, inventory = facts.get("netshop") or {}, facts.get("inventory")
    tmall = facts.get("platform") == TMALL
    visitor_label, rate_label = ("商品访客", "购买率（估）") if tmall else ("访客", "转化率")
    days = {row["date"]: row for row in netshop.get("overview") or []}
    near = [day.isoformat() for day in _days(data_date, 7)]
    prior = [day.isoformat() for day in _days(data_date - timedelta(days=7), 7)]

    def total(keys: list[str], field: str, source: dict = days) -> int | None:
        values = [(source.get(key) or {}).get(field) for key in keys]
        return None if any(value is None for value in values) else sum(values)

    causes = []
    visitors, visitors_before = total(near, "visitors"), total(prior, "visitors")
    if visitors is None or visitors_before is None:
        causes.append(_cause("visitors", visitor_label, "missing", note="缺天，没算"))
    else:
        causes.append(_cause("visitors", visitor_label, trend=trend(visitors, visitors_before),
                             current=count_text(visitors), previous=count_text(visitors_before),
                             change=change_text(visitors, visitors_before),
                             note="按商品相加，有重复" if tmall else "按天相加")
                      | {"raw": {"current": visitors, "previous": visitors_before}})

    buyers, buyers_before = total(near, "buyers"), total(prior, "buyers")
    amount, amount_before = total(near, "amountCents"), total(prior, "amountCents")
    if None in (buyers, buyers_before, amount, amount_before) or not visitors or not visitors_before:
        causes.append(_cause("conversion", rate_label, "missing", note="缺天或访客为 0，没算"))
    else:
        rate, rate_before = buyers / visitors, buyers_before / visitors_before
        price = ""
        raw = {"buyers": buyers, "previousBuyers": buyers_before, "visitors": visitors,
               "previousVisitors": visitors_before}
        if tmall:  # 买家按商品相加有重复，算不出客单价。
            price = "按商品相加算的，只看涨跌"
        else:
            raw |= {"amountCents": amount, "previousAmountCents": amount_before}
            if buyers and buyers_before:
                price = f"客单价 {money(amount // buyers)}，前 7 天 {money(amount_before // buyers_before)}"
        causes.append(_cause("conversion", rate_label, trend=trend(rate, rate_before), current=f"{rate * 100:.2f}%",
                             previous=f"{rate_before * 100:.2f}%", change=change_text(rate, rate_before), note=price)
                      | {"raw": raw})

    spend = {row["date"]: row for row in netshop.get("promotion") or []}
    now_spend, before_spend = total(near, "spendCents", spend), total(prior, "spendCents", spend)
    if not spend and facts.get("hasPromotion") is False:  # 这家店本来就没有推广数据。
        causes.append(_cause("promotion", "推广花费", "missing", note="没有数据"))
    elif now_spend is None or before_spend is None:
        causes.append(_cause("promotion", "推广花费", "missing", note="14 天没到齐，没比"))
    else:
        causes.append(_cause("promotion", "推广花费", trend=trend(now_spend, before_spend), current=money(now_spend),
                             previous=money(before_spend), change=change_text(now_spend, before_spend))
                      | {"raw": {"currentCents": now_spend, "previousCents": before_spend}})

    skus = netshop.get("skus") or []
    watched = {item["productCode"]: item for item in (inventory or {}).get("items") or []}
    fallen = sorted((sku for sku in skus
                     if sku["amountCurrentCents"] < sku["amountPreviousCents"] and not sku.get("isService")),
                    key=lambda sku: sku["amountCurrentCents"] - sku["amountPreviousCents"])[:3]
    have = set(netshop.get("skuDays") or [])
    gaps = [day for day in _days(data_date, 14) if day.isoformat() not in have]
    if not skus:
        causes.append(_cause("products", "少卖最多", "missing", note="商品数据没到"))
    elif gaps:  # 缺的那天会被当成没卖，每个商品都会显得少卖。
        causes.append(_cause("products", "少卖最多", "missing", note=f"商品数据缺 {_day_list(gaps)}，没比"))
    else:
        lines, raw = [], []
        for sku in fallen:
            item = watched.get((sku.get("merchantCode") or "").strip())
            parts = [f"{short_name(sku.get('productName') or sku['skuId'])} 少 "
                     f"{money(sku['amountPreviousCents'] - sku['amountCurrentCents'])}"]
            price, before = sku.get("priceCents"), earlier_prices.get(sku["skuId"])
            if sku.get("offSale"):
                parts.append("不在最新在售清单里，可能已下架")
            elif price is None:
                parts.append("挂牌价无数据")
            elif before is None:
                parts.append(f"挂牌价 {price / 100:,.0f} 元（只有当前价）")
            elif before != price:
                parts.append(f"挂牌价 {price / 100:,.0f} 元（7 天前 {before / 100:,.0f} 元）")
            else:
                parts.append(f"挂牌价 {price / 100:,.0f} 元（和 7 天前一样）")
            if sku.get("productStatus") == "下架":
                parts.append("已下架")
            if tmall:
                pass  # 商品对不到货品编码，不写库存。
            elif inventory is None:
                parts.append("库存没读到")
            elif item is None:
                parts.append("库存没查")
            else:
                parts.append(f"广东仓可用 {item.get('availableQuantity')}")
            lines.append("，".join(parts))
            raw.append({"name": short_name(sku.get("productName") or sku["skuId"]), "skuId": sku["skuId"], "currentCents": sku["amountCurrentCents"],
                        "previousCents": sku["amountPreviousCents"], "priceCents": price, "earlierPriceCents": before,
                        "availableQuantity": item.get("availableQuantity") if item else None})
        causes.append(_cause("products", "少卖最多", trend="down" if fallen else "flat", lines=lines,
                             note="" if fallen else "近 30 天有成交的商品里没有下降的")
                      | {"raw": {"items": raw}})

    causes.append(_competitor_cause(facts))

    if kind == "sales_yoy":
        sales = facts.get("sales") or {}

        def orders(key: str) -> str:
            return "；".join(f"{int(item['date'][5:7])} 月 {int(item['date'][8:])} 日 "
                            f"{short_name(item['productName'])} {money(item['amountCents'])}"
                            for item in sales.get(key) or []) or "无数据"

        causes.append(_cause("orders", "大单", lines=[f"今年最大：{orders('topOrders')}",
                                                     f"去年最大：{orders('topOrdersPreviousYear')}"])
                      | {"raw": {key: sales.get(key) or [] for key in ("topOrders", "topOrdersPreviousYear")}})
    return causes


def _rival_name(item: dict) -> str:
    name, brand = short_name(item.get("name") or item["skuCode"]), (item.get("brand") or "").strip()
    return f"{brand} {name}" if brand and brand not in name else name


def _rival_group(facts: dict) -> tuple[dict | None, str]:
    """(这家店对应的对标组, 找不到的原因)。自有商品在这家店近 30 天卖得最多的那组。"""
    if facts.get("platform") == TMALL:  # 榜单只有京东的。
        return None, ""
    payload = facts.get("competitors")
    if payload is None:
        return None, "市场榜单没读到"
    groups = payload.get("groups") or []
    if not groups and not payload.get("pausedOwnSkus"):
        return None, ""
    netshop = facts.get("netshop")
    if netshop is None:
        return None, "商品数据没读到，没对上对标组"
    sold = {sku["skuId"]: sku.get("amount30Cents") or 0 for sku in netshop.get("skus") or []}
    matched = [(sum(sold[sku] for sku in group["ownSkus"] if sku in sold), -group["groupId"], group)
               for group in groups if any(sku in sold for sku in group["ownSkus"])]
    return (max(matched, key=lambda item: item[:2])[2], "") if matched else (None, "")


def _competitor_cause(facts: dict) -> dict:
    group, problem = _rival_group(facts)
    if group is None:
        if problem:
            return _cause("competitor", "竞品", "missing", note=problem)
        paused = set((facts.get("competitors") or {}).get("pausedOwnSkus") or [])
        sold = {sku["skuId"] for sku in (facts.get("netshop") or {}).get("skus") or []}
        return _cause("competitor", "竞品", "unavailable", note="对标组已暂停，没比"
                      if facts.get("platform") != TMALL and paused & sold else "还没给这家店选竞品，查不了")
    if group["state"] != "done":
        return _cause("competitor", "竞品", "missing", note=f"这周没比，{group['note']}")
    rivals = [item for item in group["changes"] if item["role"] != "own"]
    stronger = [item for item in rivals if item["kind"] in ("up", "entered")]
    weaker = [item for item in rivals if item["kind"] in ("down", "dropped")]
    skipped = sum(item["skuCode"] not in group["ownSkus"] for item in group["notComparable"])
    compared = group["memberCount"] - len(group["ownSkus"]) - skipped
    newcomers = group["newcomers"]

    def moved(item: dict) -> str:
        if item["kind"] == "entered":
            return f"{_rival_name(item)} 本期新上榜"
        return f"{_rival_name(item)} 名次 {item['rankBefore']}→{item['rankNow']}，销额约 {item['gmvChangePct']:+d}%"

    parts = []
    if stronger:
        more = "；…" if len(stronger) > 3 else ""
        parts.append(f"{len(stronger)} 个竞品变强：{'；'.join(moved(item) for item in stronger[:3])}{more}")
    if newcomers:
        named = "、".join(f"{_rival_name(item)}（最高第 {item['bestRank']} 名）" for item in newcomers)
        parts.append(f"新冒出来 {len(newcomers)} 个对手：{named}")
    if not parts:
        if weaker:
            parts.append(f"没有竞品变强，{len(weaker)} 个变弱")
        elif compared > 0:
            parts.append(f"{compared} 个竞品都没有明显变化")
        else:
            return _cause("competitor", "竞品", "missing", note="对标组里没有能比的竞品")
    tail = f"（另有 {skipped} 个没比）" if skipped else ""
    return _cause("competitor", "竞品", note="；".join(parts) + tail)


def short_name(value: str, limit: int = 18) -> str:
    value = " ".join((value or "").split())
    return value if len(value) <= limit else value[:limit] + "…"


def top_prices(facts: dict, top_count: int) -> dict:
    return {sku["skuId"]: sku["priceCents"] for sku in ((facts.get("netshop") or {}).get("skus") or [])[:top_count]
            if sku.get("priceCents") is not None}
