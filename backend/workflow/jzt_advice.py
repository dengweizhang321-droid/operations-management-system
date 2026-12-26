"""每周推广建议：哪些商品的推广在亏、哪些可以考虑加、哪些快断货先别加。

只给建议，系统不改预算、出价和关键词；每次现算，不存表、不缓存。花费成交来自京准通 15 天以前的
那 30 天，保本线来自财报最近几个月的全店平均，缺货看广东仓监控，都走各域的签名只读接口。

调用方必须先过 ``can_view``：看不到成本的账号整份都不能看（结论和 ROI 放在一起能反推保本线）。
"""
from __future__ import annotations

import logging
import time
import urllib.error
from datetime import date, timedelta

from . import shop_followup_reads as reads
from . import shop_followup_rules as followup_rules
from .shop_followup_config import FollowupConfigError, _read

logger = logging.getLogger(__name__)

CONFIG_NAME = "jzt-advice.json"
# 网页代理最多等 60 秒，这里留几秒余量。
TOTAL_SECONDS = 55
INVENTORY_SECONDS = 20
MAX_MISSING_DAYS = 3
RECENT_DAYS = 7
UNASSIGNED_NOTICE_SHARE = 0.2
# 钉钉单条上限 3000 字（超了会被截断），还要给前面的巡检结果留位置。
MESSAGE_LIMIT = 2500
RECENT_GAP_DAYS = 3  # 近 7 天缺这么多天就不说“几乎没花”。
# 京准通每天只在第二天取一次，之后补记的成交看不到，实际 ROI 可能比看到的高。
# 1.6 是有意放宽的安全余量，不是测出来的补记幅度；核对完补记后按结果改。
BACKFILL_MARGIN = 1.6
PEAKS = {"6·18": "6·18", "双11": "双 11", "双12": "双 12"}
INTEGER_RULES = (
    "windowDays", "minSpendCents", "minSpendWithOrdersCents", "zeroOrderCostMultiple", "activeSpend7dCents",
    "addMinOrders", "financeMonths", "financeMaxAgeMonths", "messageTop", "minSpendDays",
    "zeroOrderPricePercent",
)
TITLE = "【每周推广建议】"
NO_CHANGE = "只是建议，系统不会改京准通"
WHERE = "“网店分析 → 推广分析”"
SEARCH_WORDS = "先看搜索词，把不相关的词否掉；一周后没好转再降预算。"


class AdviceConfigError(ValueError):
    pass


def load_config() -> dict:
    try:
        config = _read(CONFIG_NAME)
        values = config["rules"]
        if any(type(values[name]) is not int or values[name] <= 0 for name in INTEGER_RULES):
            raise ValueError("rules")
        # 汇总窗口在网店接口里固定为 30 天，改这里不会生效，所以直接当写错。
        if values["windowDays"] != 30 or type(values["addHeadroom"]) not in (int, float) or values["addHeadroom"] < 1:
            raise ValueError("rules")
        names = [shop["shopName"] for shop in config["shops"]]
        if not names or len(set(names)) != len(names) or any(
                not isinstance(value, str) or not value.strip()
                for shop in config["shops"] for value in (shop["shopName"], shop["financeShop"])):
            raise ValueError("shops")
    except (KeyError, TypeError, ValueError, FollowupConfigError) as error:
        logger.warning("jzt advice config invalid", exc_info=True)
        raise AdviceConfigError("配置文件 jzt-advice.json 写错了") from error
    return config


def can_view(principal) -> bool:
    # 第五步 5-1 合并后身份里带 can_view_cost；在那之前只有“不限范围”这一条。
    return principal.scope is None and getattr(principal, "can_view_cost", True) is True


def access(principal) -> dict:
    """页面打开时先问能不能看、哪些店有数据；只看身份和配置，不读财报、库存和推广。"""
    if not can_view(principal):
        return {"allowed": False, "shops": []}
    shops = [shop["shopName"] for shop in load_config()["shops"]]
    return {"allowed": True, "shops": shops, "otherShops": _other_shops(shops)}


def _other_shops(shops: list[str]) -> list[str]:
    """没有京准通数据的京东店，页面用来说明“另外几家没有建议”；读不到就不说。"""
    try:
        rows = _read("jd-store-accounts.json")["stores"]
        return list(dict.fromkeys(
            row["shopName"] for row in rows if row.get("enabled") and row["shopName"] not in shops))
    except (FollowupConfigError, KeyError, TypeError, AttributeError):
        logger.warning("jzt advice store list unreadable", exc_info=True)
        return []


# ---- 格式 ----

def _yuan(cents: int) -> str:
    return f"{round(cents / 100):,} 元"


def _day(value: date) -> str:
    return f"{value.month} 月 {value.day} 日"


def _days(values: list[str]) -> str:
    """连续的日期合成“12 月 3 日–7 日”。"""
    spans: list[list[date]] = []
    for value in sorted(date.fromisoformat(item) for item in values):
        if spans and value - spans[-1][1] == timedelta(days=1):
            spans[-1][1] = value
        else:
            spans.append([value, value])
    parts = []
    for start, end in spans:
        tail = f"{end.day} 日" if end.month == start.month else _day(end)
        parts.append(_day(start) if start == end else f"{_day(start)}–{tail}")
    return "、".join(parts)


def _month(value: str) -> str:
    return f"{int(value[5:7])} 月"


def _months(values: list[str]) -> str:
    first, last = values[0], values[-1]
    if first == last:
        return _month(first)
    if first[:4] == last[:4]:
        return f"{int(first[5:7])}–{int(last[5:7])} 月"
    return f"{_month(first)}–{_month(last)}"


# ---- 保本线 ----

# 财报接口把缺的行当成 0；这几项在这几家店正常不会是 0。
COST_ROWS = (("sellingExpenseCents", "销售费用"), ("promotionExpenseCents", "推广费"),
             ("otherExpenseCents", "其他费用"), ("returnAmountCents", "退货额"))

def breakeven(months: list[tuple[str, dict | None]] | None, values: dict, as_of: date) -> dict:
    """``months`` 是最近几个财报月的（月份, 这家店当月指标或 ``None``），读财报失败传 ``None``。

    ``state``：``ok`` / ``losing``（不算推广也在亏）/ ``missing``（没数算不了）。
    低线是不摊其他费用的保本 ROI，高线是全摊；乘 ``1 - 退货率`` 是因为京准通成交没扣退货。
    """
    def none(note: str, state: str = "missing") -> dict:
        return {"low": None, "high": None, "months": [], "note": note, "state": state}

    if months is None:
        return none("财报读取失败，没算保本线")
    have = [(month, metrics) for month, metrics in months if metrics]
    if not have:
        return none("财报里没有这家店最近几个月的数，没算保本线")
    latest = max(month for month, _metrics in have)
    if as_of.year * 12 + as_of.month - (int(latest[:4]) * 12 + int(latest[5:7])) > values["financeMaxAgeMonths"]:
        return none(f"财报只到 {_month(latest)}，没算保本线")
    if len(have) < values["financeMonths"]:
        return none(f"这家店的财报不足 {values['financeMonths']} 个月，没算保本线")
    gaps = []
    for month, metrics in sorted(have, key=lambda item: item[0]):
        absent = [label for key, label in COST_ROWS if not metrics.get(key)]
        if absent:
            gaps.append(f"{_month(month)}的{'、'.join(absent)}")
    if gaps:
        return none(f"财报缺 {'；'.join(gaps)}，数据不足，没算保本线")
    total = {key: sum(int(metrics.get(key) or 0) for _month_key, metrics in have) for key in (
        "grossSalesCents", "returnAmountCents", "netSalesCents", "grossProfitCents", "sellingExpenseCents",
        "promotionExpenseCents", "otherExpenseCents")}
    net, gross = total["netSalesCents"], total["grossSalesCents"]
    if net <= 0 or gross <= 0 or abs(total["returnAmountCents"]) >= gross:
        return none("财报里的销售额不对，没算保本线")
    margin = total["grossProfitCents"] / net
    keep = 1 - abs(total["returnAmountCents"]) / gross
    variable = (total["sellingExpenseCents"] - total["promotionExpenseCents"]) / net
    other = total["otherExpenseCents"] / net
    if margin - variable <= 0:
        return none("这家店不算推广也在亏，没有保本线", "losing")
    high_base = margin - variable - other
    return {
        "low": round(1 / (keep * (margin - variable)), 1),
        "high": round(1 / (keep * high_base), 1) if high_base > 0 else None,
        "months": sorted(month for month, _metrics in have),
        "note": "" if high_base > 0 else "算上管理等费用后没有盈利空间，这周不建议加",
        "state": "ok",
    }


# ---- 库存 ----

def stock_view(inventory: dict | None, as_of: date) -> dict:
    """库存快照早于昨天就当没读到：拿旧库存说“库存正常”会害人加预算。"""
    if inventory is None:
        return {"usable": False, "date": None, "items": {}}
    day = str((inventory.get("sync") or {}).get("inventoryAsOf") or "")[:10] or None
    usable = day is not None and day >= (as_of - timedelta(days=1)).isoformat()
    return {"usable": usable, "date": day, "items": {
        str(item.get("productCode") or "").strip(): item for item in inventory.get("items") or []}}


def _stock_line(item: dict, label: str) -> str:
    available = item.get("availableQuantity")
    if available is not None and available <= 0:
        return f"{label}没货了（可用 0）"
    turnover = item.get("turnoverDays")
    cover = "" if turnover is None else f"，够卖 {round(turnover)} 天"
    return f"{label}可用 {available} 台{cover}"














SHORT_RISKS = frozenset({"no_stock", "urgent", "warning"})


def _shortage(item: dict) -> str:
    """``hold|unknown|normal``，只用来决定能不能加推广。

    第三步的结论是为了不重复提醒补货；这里更保守：仓库空了、仓库页判紧急或预警的都先别加，
    人工标“库存健康”盖不过。
    """
    available = item.get("availableQuantity")
    if available is not None and available <= 0:
        return "hold"
    if SHORT_RISKS & {item.get("autoRisk"), item.get("riskOverride")}:
        return "hold"
    if item.get("riskOverride") == "healthy":
        item = {**item, "riskOverride": None}
    verdict = followup_rules.stock_verdict(item)
    if verdict in ("no_stock", "urgent", "planned"):
        return "hold"
    return "unknown" if verdict == "unknown" else "normal"


def stock_of(product: dict, stock: dict) -> tuple[str, str]:
    """``(hold|normal|unknown|unread, 显示文字)``；判不了的绝不当正常。"""
    if not stock["usable"]:
        return "unread", "没读到"
    codes = product["merchantCodes"]
    watched = [stock["items"].get(code) for code in codes]
    verdicts = [_shortage(item) if item else "unknown" for item in watched]
    out = [item for item, verdict in zip(watched, verdicts) if verdict == "hold"]
    if out:
        several = len(codes) > 1
        lines = [_stock_line(item, followup_rules.short_name(item.get("productName") or item["productCode"], 12) + " "
                             if several else "") for item in out[:2]]
        return "hold", "；".join(lines) + (f" 等 {len(out)} 个规格" if len(out) > 2 else "")
    if not codes or product["codeMissing"] or "unknown" in verdicts:
        return "unknown", "没查到"
    return "normal", "正常"


# ---- 分类 ----

def classify(
    product: dict, stock: str, average_cents: float | None, line: dict, values: dict, recent_gap: int = 0,
) -> tuple | None:
    """从上往下命中第一条就停，返回 ``(类别, 原因)``；不够门槛的商品返回 ``None``。"""
    spend, orders = product["spendCents"], product["orders"]
    active = product["recentSpendCents"] >= values["activeSpend7dCents"]
    roi = round(product["gmvCents"] / spend, 1) if spend else None
    low, high = line["low"], line["high"]
    big = spend >= values["minSpendCents"]
    price, price_share = product["minPriceCents"], values["zeroOrderPricePercent"]
    sold_without_order = orders == 0 and product["gmvCents"] > 0
    # 近 7 天缺了好几天时，花得少可能只是没数。
    idle = f"近 7 天缺 {recent_gap} 天数据，看不准" if recent_gap >= RECENT_GAP_DAYS else ""
    no_orders = orders == 0 and not sold_without_order and big and (
        average_cents is None or spend >= values["zeroOrderCostMultiple"] * average_cents)
    # 花费离一件货的价钱还远时，补记来一单就翻过来了。
    zero = no_orders and price is not None and spend * 100 >= price_share * price
    below = orders > 0 and spend >= values["minSpendWithOrdersCents"] and low is not None and roi < low
    # 补记上来也够不着低线才算在亏：成交放大安全余量仍不够，再多一单也不够。
    losing_money = (below and round(product["gmvCents"] * BACKFILL_MARGIN) < round(low * spend)
                    and product["gmvCents"] * (orders + 1) < round(low * spend) * orders)
    may_reduce = line["state"] != "losing"
    # 推广没开几天时花费和成交还看不出好坏，不下减和加的结论。
    settled = product["spendDays"] >= values["minSpendDays"]
    if not product["onSale"]:
        if active and may_reduce:
            return "reduce", "已下架，还在花钱"
        return ("unclear", f"已下架，{idle or '近 7 天几乎没花'}") if big and low is not None else None
    if active and stock == "hold":
        reason = "快断货，补货到之前先别加"
        if settled and losing_money:
            reason += f"；推广也在亏（ROI {roi}，保本要 {low}）"
        elif settled and zero and may_reduce:
            reason += f"；这 30 天花了 {_yuan(spend)}，没有成交"
        return "stock_hold", reason
    if not settled:
        if big and (low is not None or (orders == 0 and may_reduce)):
            return "unclear", f"数据不足，先不判断（30 天里只有 {product['spendDays']} 天花过钱）"
        return None
    if active and zero and may_reduce:
        return "reduce", f"花了 {_yuan(spend)}，没有成交"
    if active and losing_money:
        return "reduce", f"ROI {roi}，保本要 {low}"
    strong = high is not None and roi is not None and roi >= high * values["addHeadroom"]
    if active and big and strong and orders >= values["addMinOrders"] and stock != "hold":
        return "add", {
            "normal": "ROI 高出保本线不少，库存也够",
            "unread": "库存没读到，加之前先看库存",
        }.get(stock, "库存没查到，加之前先看库存")
    # 没有保本线时只列没成交的和快断货的；没过售价门槛的没成交商品仍要看得见。
    if not big or (low is None and not (active and may_reduce and (no_orders or sold_without_order))):
        return None
    if sold_without_order:
        reason = "有成交额，成交单却是 0，看不准"
    elif orders == 0:
        if not no_orders:
            reason = "没有成交，还没到建议减的线"
        elif not active:
            reason = f"没有成交，{idle or '近 7 天几乎没花'}"
        elif price is None:
            reason = "没有成交，查不到售价，可能在亏，先观察"
        else:
            reason = f"没有成交，花费还不到最低售价的 {price_share}%，可能在亏，先观察"
    elif not active:
        reason = idle or "近 7 天几乎没花，先不动"
    elif below:
        reason = f"ROI {roi}，低于保本线 {low}，可能在亏，先观察"
    elif roi < low:
        reason = f"ROI {roi} 低于保本线，花费还不到 {_yuan(values['minSpendWithOrdersCents'])}"
    elif strong:
        reason = f"单数不到 {values['addMinOrders']}，看不准"
    elif high is None:
        reason = f"ROI {roi}，过了保本线，这周不建议加"
    else:
        reason = f"ROI {roi}，过了保本线，还没高到能加"
    return "unclear", reason


# ---- 单店 ----

def data_gap(facts: dict | None) -> str:
    """推广数据不够出建议时说明原因。"""
    if facts is None:
        return "京准通数据读取失败，这家店这周不出建议。"
    missing = facts["window"]["missingDays"]
    if len(missing) > MAX_MISSING_DAYS:
        return f"京准通数据缺 {len(missing)} 天（{_days(missing)}），这家店这周不出建议。"
    if len(facts["recent"]["missingDays"]) >= RECENT_DAYS:
        return "近 7 天没有京准通数据，这家店这周不出建议。"
    if not facts.get("masterSnapshotDate"):
        return "缺京东商品主数据，这家店这周不出建议。"
    return ""


def _empty_report(shop_name: str, facts: dict | None, reason: str) -> dict:
    return {
        "shopName": shop_name, "state": "missing", "missing": [reason], "notes": [reason],
        "window": (facts or {}).get("window"), "recent": (facts or {}).get("recent"),
        "total": None, "breakeven": None, "items": [], "unclearCount": 0, "unassigned": None, "nextDayDates": None,
    }


def shop_report(shop_name: str, facts: dict | None, line: dict, stock: dict, values: dict) -> dict:
    gap = data_gap(facts)
    if gap:
        return _empty_report(shop_name, facts, gap)
    unassigned = facts["unassigned"]
    total = {key: unassigned[key] + sum(product[key] for product in facts["products"])
             for key in ("spendCents", "gmvCents", "orders")}
    average = total["spendCents"] / total["orders"] if total["orders"] else None
    items = []
    for product in facts["products"]:
        code, text = stock_of(product, stock)
        verdict = classify(product, code, average, line, values, len(facts["recent"]["missingDays"]))
        if verdict is None:
            continue
        spend = product["spendCents"]
        items.append({
            "kind": verdict[0], "reason": verdict[1], "stock": code, "stockText": text,
            "spuId": product["spuId"], "productName": product["productName"], "onSale": product["onSale"],
            "spendCents": spend, "orders": product["orders"], "recentSpendCents": product["recentSpendCents"],
            "roi": round(product["gmvCents"] / spend, 1) if spend else None,
        })
    order = ("reduce", "stock_hold", "add", "unclear")
    items.sort(key=lambda item: (
        order.index(item["kind"]),
        -(item["spendCents"] if item["kind"] == "unclear" else item["recentSpendCents"]), item["spuId"]))

    missing, notes = [], []
    if line["state"] == "missing":
        missing.append(line["note"])
        notes.append(f"{line['note']}。这周只列没成交的和快断货的。")
    elif line["state"] == "losing":
        notes.append(f"{line['note']}。这周只列快断货的。")
    elif line["note"]:
        notes.append(f"{line['note']}。")
    if not stock["usable"]:
        missing.append("广东仓库存没读到")
        head = "广东仓库存没读到" if stock["date"] is None else (
            f"广东仓库存只到 {_day(date.fromisoformat(stock['date']))}")
        notes.append(f"{head}，这周没法判断快断货。加预算前请先看库存。")
    if facts["window"]["missingDays"]:
        notes.append(f"30 天里缺 {_days(facts['window']['missingDays'])}的京准通数据，下面按有数的天算。")
    if facts["recent"]["missingDays"]:
        notes.append(f"近 7 天花费缺 {_days(facts['recent']['missingDays'])}。")
    share = unassigned["spendCents"] / total["spendCents"] if total["spendCents"] else 0
    return {
        "shopName": shop_name, "state": "partial" if missing else "done", "missing": missing, "notes": notes,
        "window": facts["window"], "recent": facts["recent"], "nextDayDates": facts["nextDayDates"],
        "total": {"spendCents": total["spendCents"], "orders": total["orders"],
                  "roi": round(total["gmvCents"] / total["spendCents"], 1) if total["spendCents"] else None},
        "breakeven": {key: line[key] for key in ("low", "high", "months", "note")},
        "items": items, "unclearCount": sum(1 for item in items if item["kind"] == "unclear"),
        "unassigned": {
            **unassigned, "sharePercent": round(share * 100),
            "note": (f"有 {_yuan(unassigned['spendCents'])}（{round(share * 100)}%）京东没有分到具体商品，没法判断。"
                     if share > UNASSIGNED_NOTICE_SHARE else ""),
        },
    }


# ---- 文字 ----

def peak_note(window: dict | None) -> str:
    """汇总窗口里有大促就提醒 ROI 偏高；日期表和单店异常跟进共用。"""
    if not window:
        return ""
    try:
        promotions = _read("shop-followup.json")["calendar"]["promotions"]
        start, end = date.fromisoformat(window["start"]), date.fromisoformat(window["end"])
        names = []
        for promotion in promotions:
            name = PEAKS.get(str(promotion["name"]).split()[0])
            month, day = (int(part) for part in promotion["monthDay"].split("-"))
            if name and any(start <= date(year, month, day) <= end for year in (start.year, end.year)):
                names.append(name)
    except (FollowupConfigError, KeyError, TypeError, ValueError, IndexError):
        logger.warning("jzt advice peak calendar unreadable", exc_info=True)
        return ""
    return f"这 30 天含{'、'.join(names)}，ROI 会比平时高。" if names else ""


def window_note(computed: list[dict]) -> str:
    """看的是哪 30 天、其中几天的数据是第二天取的。"""
    window = computed[0]["window"]
    text = (f"这里看的是 {_day(date.fromisoformat(window['start']))}–"
            f"{_day(date.fromisoformat(window['end']))}")
    days = [(report["shopName"], report["nextDayDates"]) for report in computed]
    if not any(count for _name, count in days):
        return f"{text}。"
    counts = (f"其中 {days[0][1]} 天" if len({count for _name, count in days}) == 1
              else "、".join(f"{name} {count} 天" for name, count in days))
    return f"{text}，{counts}的数据是第二天取的，之后补上的成交没算进来，ROI 可能偏低。"


def _item_line(item: dict) -> str:
    name = followup_rules.short_name(item["productName"] or item["spuId"])
    if item["kind"] == "stock_hold":
        return f"· {name}：广东仓{item['stockText']}"
    if item["kind"] == "add":
        tail = "库存正常" if item["stock"] == "normal" else item["reason"]
        return f"· {name}：ROI {item['roi']}，{item['orders']} 单，{tail}"
    recent = f"近 7 天花 {_yuan(item['recentSpendCents'])}"
    if not item["onSale"]:
        return f"· {name}：已下架，还在花钱，{recent}"
    if not item["orders"]:
        return f"· {name}：花 {_yuan(item['spendCents'])}，没有成交，{recent}"
    return f"· {name}：花 {_yuan(item['spendCents'])}，{item['orders']} 单，ROI {item['roi']}，{recent}"


def _shop_text(report: dict, top: int) -> str:
    lines = [report["shopName"]]
    if report["state"] == "missing":
        return "\n".join(lines + report["notes"])
    total, line, window = report["total"], report["breakeven"], report["window"]
    summary = (f"{_day(date.fromisoformat(window['start']))}–{_day(date.fromisoformat(window['end']))}"
               f"花 {_yuan(total['spendCents'])}，ROI {total['roi'] if total['roi'] is not None else '无'}。")
    if line["low"] is not None:
        summary += f"保本要 {line['low']}" + (
            f"，算上管理等费用要 {line['high']}。" if line["high"] is not None else "。")
    lines.append(summary)
    lines += report["notes"]
    groups = {kind: [item for item in report["items"] if item["kind"] == kind]
              for kind in ("reduce", "stock_hold", "add")}

    def listed(items: list) -> list[str]:
        rest = len(items) - top
        return [_item_line(item) for item in items[:top]] + (
            [f"还有 {rest} 个，在{WHERE}看。"] if rest > 0 else [])

    if not any(groups.values()):
        lines += ["", "这周没有要调整的。"]
    else:
        reduce = groups["reduce"]
        if reduce:
            cost = sum(item["spendCents"] for item in reduce)
            lines += ["", f"建议减（{len(reduce)} 个，30 天共花 {_yuan(cost)}）", *listed(reduce), SEARCH_WORDS]
        elif line["low"] is not None:
            lines += ["", "没有建议减的商品。"]
        if groups["stock_hold"]:
            lines += ["", "先别加（快断货）", *listed(groups["stock_hold"])]
        if groups["add"]:
            lines += ["", f"可以考虑加（{len(groups['add'])} 个）", *listed(groups["add"])]
    if report["unassigned"]["note"]:
        lines.append(report["unassigned"]["note"])
    return "\n".join(lines)


def message(reports: list[dict], peak: str, top: int) -> str:
    """完整版文字；超长时每类先减到 2 个，再减到 1 个。"""
    footer = []
    computed = [report for report in reports if report["state"] != "missing"]
    if computed:
        months = sorted({month for report in computed for month in report["breakeven"]["months"]})
        if months:
            footer.append(f"保本线用 {_months(months)}财报的全店平均算，单个商品会有高低。")
        footer.append(window_note(computed))
        if peak:
            footer.append(peak)
    for limit in (top, 2, 1):
        parts = [f"{TITLE}{NO_CHANGE}", *(_shop_text(report, min(limit, top)) for report in reports)]
        if footer:
            parts.append("".join(footer))
        text = "\n\n".join(parts)
        if len(text) <= MESSAGE_LIMIT:
            break
    return text


# ---- 取数 ----

def _safe(label: str, loader):
    try:
        return loader()
    except Exception:
        logger.warning("jzt advice read failed: %s", label, exc_info=True)
        return None


def _finance_months(month_list: list[str] | None, shop: dict, principal, deadline: float):
    if month_list is None:
        return None

    def read(month: str) -> dict | None:
        try:
            payload = reads.finance({"month": month, "shop": shop["financeShop"]}, principal, deadline)
        except urllib.error.HTTPError as error:
            if error.code == 400:  # 这几个月的财报里没有这家店。
                return None
            raise
        current = payload.get("current") or {}
        return current if current.get("netSalesCents") or current.get("grossSalesCents") else None

    return _safe("finance", lambda: [(month, read(month)) for month in month_list])


def advise(shop_names: list[str], as_of: date, principal) -> dict:
    """``shop_names`` 为空算配置里的全部店；调用方负责先判断权限和店名。"""
    config = load_config()
    values = config["rules"]
    shops = [shop for shop in config["shops"] if not shop_names or shop["shopName"] in shop_names]
    deadline = time.monotonic() + TOTAL_SECONDS
    stock = stock_view(_safe("inventory", lambda: reads.inventory(
        principal, min(deadline, time.monotonic() + INVENTORY_SECONDS))), as_of)
    month_list = _safe("finance months", lambda: sorted(
        item["month"] for item in reads.finance({}, principal, deadline)["months"])[-values["financeMonths"]:])
    reports = []
    for index, shop in enumerate(shops):
        # 每家店最多用“剩余时间 ÷ 剩余店数”，一家慢不挤掉另一家。
        now = time.monotonic()
        limit = now + (deadline - now) / (len(shops) - index)
        facts = _safe("jzt facts", lambda: reads.jzt_facts(shop["shopName"], as_of, principal, limit))
        line = None
        if not data_gap(facts):
            line = breakeven(_finance_months(month_list, shop, principal, limit), values, as_of)
        reports.append(shop_report(shop["shopName"], facts, line, stock, values))
    peak = peak_note(next((report["window"] for report in reports if report["state"] != "missing"), None))
    return {
        "asOf": as_of.isoformat(), "peakNote": peak, "stockDate": stock["date"], "stockUsable": stock["usable"],
        "text": message(reports, peak, values["messageTop"]), "shops": reports,
    }
