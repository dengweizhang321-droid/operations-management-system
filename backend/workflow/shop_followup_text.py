"""单店异常跟进的消息文字（纯拼装）。数字都由规则算好后传进来，AI 不参与。"""
from __future__ import annotations

from datetime import date

from .shop_followup_rules import NOT_COVERED_LINE, OVERVIEW_LABELS, change_text, money, short_name, trend

CLOSED_LABELS = {"sales_mom": "比前 7 天少卖的问题", "sales_yoy": "同比问题", "stock_out": "缺货问题"}
RESEND = "上次消息可能没送到，再说一次。"


def day(value: str | date) -> str:
    value = date.fromisoformat(value) if isinstance(value, str) else value
    return f"{value.month} 月 {value.day} 日"


def percent(drop_bp: int) -> str:
    return f"{round(drop_bp / 100)}%"


def sales_amounts(kind: str, evidence: dict, platform: str = "京东") -> str:
    if kind == "sales_mom":
        return (f"近 7 天成交 {money(evidence['current'])}，前 7 天 {money(evidence['previous'])}"
                f"（{OVERVIEW_LABELS[platform]}）")
    return (f"近 7 天发货 {money(evidence['current'])}，去年同期 {money(evidence['previous'])}"
            "（按发货额计算：吉客云正向发货额，没扣退款）")


def cause_lines(causes: list, with_products: bool) -> list[str]:
    lines = []
    for cause in causes:
        if cause["id"] == "orders":
            lines += [f"· {line}" for line in cause["lines"]]
        elif cause["state"] != "ok" or cause["id"] == "competitor":
            lines.append(f"· {cause['label']}：{cause['note']}")
        elif cause["id"] == "products":
            if not cause["lines"]:
                lines.append(f"· {cause['note']}")
            elif with_products:
                lines += ["· 少卖最多：", *[f"  {line}" for line in cause["lines"]]]
            else:
                lines.append(f"· 少卖最多的商品有 {len(cause['lines'])} 个，明细略")
        else:
            label = "访客（按天相加）" if cause["label"] == "访客" else cause["label"]
            line = f"· {label}：{cause['currentText']}，前 7 天 {cause['previousText']}"
            if cause["changeText"]:
                line += f"，{cause['changeText']}"
            if cause["id"] == "conversion" and cause["note"]:
                line += f"；{cause['note']}"
            elif cause["label"] == "商品访客":
                line += f"（{cause['note']}）"
            lines.append(line)
    return lines


SUMMARY_ADVICE = {"visitors": "先看流量入口", "conversion": "先看详情页和价格", "promotion": "先看推广计划",
                  "price": "先看卖了哪些低价货"}


def _change_size(cause: dict) -> int:
    """“降 24%”里的 24；持平或对比期为 0 时记 0，不参与排序。"""
    words = cause["changeText"].split()
    return int(words[1].rstrip("%")) if len(words) == 2 else 0


def _price(causes: list) -> dict | None:
    """客单价不单独列一项归因，成交额和成交人数在转化率那项里。"""
    raw = next((cause.get("raw") for cause in causes if cause["id"] == "conversion" and cause["state"] == "ok"), None)
    if not raw or "amountCents" not in raw or not raw.get("buyers") or not raw.get("previousBuyers"):
        return None
    current, previous = raw["amountCents"] // raw["buyers"], raw["previousAmountCents"] // raw["previousBuyers"]
    return {"id": "price", "label": "客单价", "state": "ok", "trend": trend(current, previous),
            "changeText": change_text(current, previous)}


def _new_spend(cause: dict) -> int | None:
    """前 7 天没花推广费、近 7 天花了：算不出百分比，单独说金额。"""
    raw = cause.get("raw") or {}
    if cause["id"] != "promotion" or cause["state"] != "ok" or raw.get("previousCents") != 0:
        return None
    return raw.get("currentCents") or None


def summary_text(kind: str, causes: list) -> str:
    """按变化幅度写一两句；只提有数据的项目，数字和上面的明细一致。"""
    known = [cause for cause in causes if cause["id"] in SUMMARY_ADVICE and cause["state"] == "ok"]
    price = _price(causes)
    known += [price] if price else []
    lead = "和前 7 天比，" if kind == "sales_yoy" else ""
    if not known:
        return "访客、转化率和推广花费都缺数，请看明细。"
    spent = next((value for value in map(_new_spend, known) if value), None)
    started = f"推广花费前 7 天是 0，近 7 天 {money(spent)}" if spent else ""
    changed = sorted((cause for cause in known if cause["trend"] in ("up", "down") and _change_size(cause)),
                     key=_change_size, reverse=True)
    if not changed:
        labels = [cause["label"] for cause in known if not _new_spend(cause)]
        quiet = f"{'、'.join(labels)}{'都' if len(labels) > 1 else ''}没有明显变化" if labels else ""
        return f"{lead}{'；'.join(part for part in (started, quiet) if part)}，请看商品明细。"
    listed = changed[:2]
    falling = [cause for cause in changed if cause["trend"] == "down"]
    if falling and not any(cause["trend"] == "down" for cause in listed):
        listed = [changed[0], falling[0]]  # 下降的那项不能因为排第三就不提。
    parts, advised = [], False
    for index, cause in enumerate(listed):
        head = "变化最大的是" if index == 0 else "其次是" if cause is changed[1] else "下降的还有"
        part = f"{head}{cause['label']}，{cause['changeText']}"
        if cause["trend"] == "down" and not advised:
            part, advised = f"{part}，{SUMMARY_ADVICE[cause['id']]}", True
        parts.append(part)
    if started:
        parts.append(started)
    if not advised:
        parts.append("没有下降的项，请看商品明细")
    return f"{lead}{'；'.join(parts)}。"


def stock_title(evidence: dict, object_key: str, name: str) -> str:
    title = f"{object_key} {short_name(name)}"
    if evidence.get("verdict") == "no_stock":
        return f"{title} 无库存可用"
    return f"{title} 紧急补货，没有备货计划"


def unknown_line(code: str, product: dict) -> str:
    reason = product.get("unknownReason") or "资料不全"
    subject = "缺不缺货" if reason == "没有可用库存数" else "紧不紧急"
    action = "补上" if reason == "没填生产周期" else "核对"
    return (f"{code} {short_name(product.get('name') or '')} {reason}，判断不了{subject}。"
            f"请到广东仓监控{action}；在那之前不再提醒，页面一直列着。")


def stock_sales_line(evidences: list[dict]) -> str:
    """涉及几个 SKU、卖了多少；几家店缺同一个货时给合计。"""
    skus = sum(item.get("skuCount", len(item.get("skuIds") or [])) for item in evidences)
    amounts = [item.get("amount30Cents") for item in evidences]
    total = None if None in amounts else sum(amounts)
    prefix = f"{len(evidences)} 家合计" if len(evidences) > 1 else ""
    if evidences[0].get("basis") == "shipment":  # 天猫按吉客云发货，没有 SKU。
        return f"{prefix}近 30 天发货 {money(total)}"
    return f"{prefix}涉及 {skus} 个 SKU，近 30 天成交 {money(total)}"


def stock_lines(evidence: dict) -> list[str]:
    available = evidence.get("available")
    line = f"广东仓可用 {'无记录' if available is None else available}"
    if evidence.get("turnoverDays") is not None:
        line += f"，按销量能卖 {round(evidence['turnoverDays'])} 天"
    if evidence.get("leadDays") is not None:
        line += f"，生产要 {evidence['leadDays']} 天"
    lines = [line]
    status, quantity = evidence.get("planStatus"), evidence.get("planQuantity")
    ordered = f"，{day(evidence['planOrderDate'])}下单" if evidence.get("planOrderDate") else ""
    if status == "confirmed" and quantity:
        lines.append(f"备货计划：已确认 {quantity}{ordered}")
    elif status == "draft":
        lines.append("备货计划：有一张草稿没确认")
    else:
        lines.append("备货计划：没有")
    lines.append(stock_sales_line([evidence]))
    return lines


def first_block(issue, with_products: bool) -> list[str]:
    evidence = issue.evidence
    if issue.kind == "stock_out":
        return [stock_title(evidence, issue.object_key, issue.object_name), *stock_lines(evidence)]
    compare = "比前 7 天" if issue.kind == "sales_mom" else "比去年同期"
    lines = [f"{compare}少卖 {percent(evidence['dropBp'])}", sales_amounts(issue.kind, evidence, issue.platform),
             *cause_lines(evidence.get("causes") or [], with_products)]
    if issue.kind == "sales_yoy":
        lines.append("访客、转化和推广没有去年的数据，上面是和前 7 天比。")
    return lines


def _short_causes(causes: list) -> str:
    parts, fallen = [], ""
    for cause in causes:
        if cause["id"] in SUMMARY_ADVICE:
            if cause["state"] == "ok":
                spent = _new_spend(cause)
                change = f"从 0 到 {money(spent)}" if spent else cause["changeText"] or "没法比"
                parts.append(f"{cause['label']}{change}")
            else:
                parts.append(f"{cause['label']}{'没有数据' if cause['note'] == '没有数据' else '缺数'}")
        elif cause["id"] == "products":
            items = (cause.get("raw") or {}).get("items") or []
            if cause["state"] != "ok":
                fallen = "少卖最多没比。"
            elif items:
                gap = items[0]["previousCents"] - items[0]["currentCents"]
                fallen = f"少卖最多：{items[0]['name']}，少 {money(gap)}"
    price = _price(causes)
    if price and price["trend"] == "down":
        parts.append(f"客单价{price['changeText']}")
    summed = "（访客、购买率按商品相加）" if any(cause["label"] == "商品访客" for cause in causes) else ""
    return f"和前 7 天比{summed}：{'，'.join(parts)}。{fallen}"


def first_short(issue) -> list[str]:
    """几家店合在一条里时用的短写法，明细到页面看。"""
    evidence = issue.evidence
    if issue.kind == "stock_out":
        available = evidence.get("available")
        if evidence.get("verdict") == "no_stock":
            status, quantity = evidence.get("planStatus"), evidence.get("planQuantity")
            detail = (f"备货计划已确认 {quantity}" if status == "confirmed" and quantity
                      else "备货计划是草稿" if status == "draft" else "没有备货计划")
        else:
            detail = f"可用 {'无记录' if available is None else available}"
            if evidence.get("turnoverDays") is not None:
                detail += f"，能卖 {round(evidence['turnoverDays'])} 天"
            if evidence.get("leadDays") is not None:
                detail += f"，生产要 {evidence['leadDays']} 天"
        return [f"{stock_title(evidence, issue.object_key, issue.object_name)}：{detail}"]
    compare = "比前 7 天" if issue.kind == "sales_mom" else "比去年同期"
    amounts = sales_amounts(issue.kind, evidence, issue.platform)
    if issue.kind == "sales_yoy":
        amounts = amounts.split("（")[0] + "（按发货额）"
    return [f"{compare}少卖 {percent(evidence['dropBp'])}：{amounts}", _short_causes(evidence.get("causes") or [])]


def remind_block(issue, age: int) -> list[str]:
    evidence = issue.evidence
    if issue.kind == "stock_out":
        return [f"缺货问题已经第 {age} 天，还没恢复：{stock_title(evidence, issue.object_key, issue.object_name)}",
                *stock_lines(evidence), "这是最后一次提醒，之后只在页面显示。"]
    amounts = sales_amounts(issue.kind, evidence, issue.platform)
    return [f"{CLOSED_LABELS[issue.kind]}已经第 {age} 天，还没恢复。{amounts}，"
            f"少 {percent(evidence['dropBp'])}。这是最后一次提醒，之后只在页面显示。"]


def closed_block(issue, age: int) -> list[str]:
    subject = CLOSED_LABELS[issue.kind]
    if issue.kind == "stock_out":
        subject += f" {issue.object_key} {short_name(issue.object_name)}"
    if issue.status == "out_of_scope":
        return [f"{subject}：{issue.close_reason}。"]
    if issue.status == "recovered" and str(issue.close_reason or "").strip() == "已有备货计划":
        return [f"{subject}已安排备货，结案。已有备货计划（实际到货以库存恢复为准），从发现到结案 {age} 天。"]
    reason = f"{issue.close_reason}，" if issue.close_reason else ""
    return [f"{subject}已恢复，结案。{reason}从发现到结案 {age} 天。"]


def weekly_block(issue, age: int) -> list[str]:
    drop = issue.evidence.get("dropBp")
    change = f"比去年同期少 {percent(drop)}" if drop and drop > 0 else "已不低于去年同期"
    first = issue.first_evidence.get("dropBp")
    found = f"（发现时少 {percent(first)}）" if first else ""
    return [f"同比问题还在：近 7 天发货{change}{found}，已经第 {age} 天。"]


def missing_block(missing: dict, checked: list[str], found_today: bool) -> list[str]:
    lines = ["有数据没到，今天有项目没判断：" if set(missing) - {"日期表"} else "日期表需要补填："]
    lines += [f"· {label}：{'；'.join(reasons)}" for label, reasons in missing.items()]
    if checked:
        lines.append(f"{'、'.join(checked)}已查" + ("。" if found_today else "，没有新问题。"))
    return lines


def config_broken(local, reason: str) -> str:
    """整个跟进配置用不了时发的那条。"""
    return "\n".join(["【问题跟进】今天没有检查任何店",
                      f"{day(local.date())} {local:%H:%M}，配置写错：{reason}",
                      "改好后下次检查照常。"])


def brief_shop(name: str) -> str:
    """“志高商用厨电旗舰店” → “厨电”，“天猫-志高亿用专卖店” → “天猫亿用”。"""
    if name.startswith("天猫-"):
        return "天猫" + name.removeprefix("天猫-").removeprefix("志高").removesuffix("专卖店")
    return name.removeprefix("志高").removeprefix("商用").removesuffix("旗舰店") or name


def gap_lines(items: list, total: int) -> list[str]:
    """几家店合在一条里时，没查成的每家一行；原因一样的合成一行。"""
    grouped: dict[tuple, list] = {}
    calendar: list[str] = []
    lines = []
    for item in items:
        name = item["shops"][0]
        if item.get("failed"):
            lines.append(f"{name}：{item['failed']}")
            continue
        missing = dict(item["missing"])
        calendar += missing.pop("日期表", [])
        if missing:
            reasons = "；".join(dict.fromkeys(reason for values in missing.values() for reason in values))
            grouped.setdefault(("、".join(missing), reasons), []).append(name)
    for (labels, reasons), names in grouped.items():
        who = (f"{total} 家都" if len(names) == total else
               names[0] if len(names) == 1 else "、".join(brief_shop(name) for name in names))
        lines.append(f"{who}没查{labels}：{reasons}")
    if calendar:
        lines.append(f"日期表需要补填：{'；'.join(dict.fromkeys(calendar))}")
    return lines


def coverage_line(stock: dict) -> str:
    if stock.get("state") == "not_covered":
        return f"{NOT_COVERED_LINE}。"
    coverage = stock["coverage"]
    if coverage.get("basis") == "shipment":
        text = f"这次只查了广东仓监控里的货品，占这家店近 30 天发货额 {round(coverage['bp'] / 100)}%"
    else:
        text = f"缺货只查了监控清单里的货品，约占本店近 30 天销售额 {round(coverage['bp'] / 100)}%"
        if coverage["days"] < 30:
            text += f"（商品数据只有 {coverage['days']} 天）"
    planned = sum(product["verdict"] == "planned" for product in stock["products"].values())
    return text + "。" + (f"另有 {planned} 个已有备货计划，不重复提醒。" if planned else "")
