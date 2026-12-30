"""“问题跟进”页面显示的文字（只读拼装，不访问数据库）。

数字格式和钉钉消息共用同一套函数；页面只负责摆放，不出现内部编号、英文状态码和批次号。
"""
from __future__ import annotations

from datetime import date, datetime

from . import shop_followup_rules as rules, shop_followup_text as text

COMPARE = {"sales_mom": "比前 7 天", "sales_yoy": "比去年同期"}
BASE_LABEL = {"sales_mom": "前 7 天", "sales_yoy": "去年同期"}
AMOUNT_LABEL = {"sales_mom": "成交", "sales_yoy": "发货"}
NOTICE = {
    "sent": ("已发", "success"), "prepared": ("待发", "pending"), "pending": ("待发", "pending"),
    "not_sent": ("没发出（下次再发）", "warning"), "unknown": ("不确定有没有发到", "neutral"),
}
CLOSED_LABELS = {"recovered": "已恢复", "corrected": "已撤销", "out_of_scope": "不再判断", "ignored": "已忽略"}
STOCK_STATES = {
    "no_stock": "无库存可用", "urgent": "紧急补货", "planned": "已有备货计划", "normal": "不缺货",
}


def _short_date(value: str) -> str:
    return value[5:10]


def _local(value: str | datetime) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    return parsed.astimezone(rules.SHANGHAI)


def change(drop_bp: int | None) -> str:
    """"少 29%" / "多 3%" / "持平"。"""
    if drop_bp is None:
        return "没法比"
    value = round(drop_bp / 100)
    return "持平" if value == 0 else f"少 {value}%" if value > 0 else f"多 {abs(value)}%"


def _tag(label: str, tone: str) -> dict:
    return {"label": label, "tone": tone}


def _sales_row(kind: str, result: dict, has_open: bool) -> tuple[str, dict]:
    if result.get("state") == "missing":
        return "；".join(result.get("missing") or []) + "，没有判断", _tag("缺数", "warning")
    amounts = (f"近 7 天{AMOUNT_LABEL[kind]} {rules.money(result['current'])}，"
               f"{BASE_LABEL[kind]} {rules.money(result['previous'])}")
    suffix = "（按发货额）" if kind == "sales_yoy" else ""
    if result.get("state") == "not_comparable":
        reason = "去年同期没有发货，没法比" if kind == "sales_yoy" else "对比期没有成交额"
        return f"{amounts}{suffix}。{reason}", _tag("没法比", "neutral")
    if kind == "sales_yoy" and result["current"] >= result["previous"] * 4:  # 只改显示。
        return (f"近 7 天发货 {rules.money(result['current'])}。去年同期只有 {rules.money(result['previous'])}，"
                f"差得太多，不比{suffix}", _tag("没法比", "neutral"))
    line = f"{amounts}，{change(result['dropBp'])}{suffix}"
    skipped = result.get("skipped") or []
    # 日期表只挡新问题；已经在跟的问题照常显示有没有问题。
    if skipped and not has_open:
        if rules.LIST_ONLY in skipped:
            return f"{line}。{rules.LIST_ONLY}，不开新问题", _tag("只列数字", "pending")
        label = "春节前后（只列数字）" if any("春节" in name for name in skipped) else "大促回落期（只列数字）"
        return f"{line}。{'、'.join(skipped)}，只列数字，不开新问题", _tag(label, "pending")
    return line, _tag("有问题", "danger") if result.get("met") else _tag("正常", "success")


def _stock_row(stock: dict, calendar_day: bool) -> tuple[str, dict]:
    if stock.get("state") == "not_covered":
        return rules.NOT_COVERED_LINE, _tag("没查", "neutral")
    if stock.get("state") != "done":
        return "；".join(stock.get("missing") or []) + "，没有判断", _tag("缺数", "warning")
    coverage = stock["coverage"]
    shipped = coverage.get("basis") == "shipment"  # 天猫按吉客云发过的货品算。
    unit, base = ("货品", "发货额") if shipped else (" SKU", "销售额")
    line = (f"只查监控清单内的 {coverage.get('matchedSkuCount', 0)} 个{unit}，"
            f"约占本店近 30 天{base} {round(coverage['bp'] / 100)}%")
    if not shipped and coverage["days"] < 30:
        line += f"（商品数据只有 {coverage['days']} 天）"
    counts = {key: sum(item["verdict"] == key for item in stock["products"].values())
              for key in ("no_stock", "urgent", "planned")}
    found = []
    if counts["no_stock"]:
        found.append(f"无库存可用 {counts['no_stock']} 个")
    if counts["urgent"]:
        found.append(f"紧急且没备货计划 {counts['urgent']} 个")
    problem = bool(found)
    unknown = rules.unknown_codes(stock)
    if unknown:
        listed = "、".join(f"{code}（{stock['products'][code].get('unknownReason') or '资料不全'}）" for code in unknown)
        found.append(f"{len(unknown)} 个货品判断不了，请到广东仓监控补资料：{listed}")
    if counts["planned"]:
        found.append(f"另有 {counts['planned']} 个已有备货计划，不提醒")
    healthy = rules.codes_with(stock, "manual_healthy")
    if healthy:
        found.append(f"另有 {len(healthy)} 个人工标为健康，不判断：{'、'.join(healthy)}")
    if not problem:
        found.insert(0, "能判断的里面没有要处理的" if unknown else "清单内没有要处理的")
    if calendar_day and not problem:
        found.append("缺货不受日期表影响")
    tag = (_tag("有问题", "danger") if problem else
           _tag("部分判断不了", "neutral") if unknown else _tag("正常", "success"))
    if stock.get("listOnly"):
        found.append(f"{rules.LIST_ONLY}，不开新问题")
        tag = _tag("只列数字", "pending")
    return f"{line}。{'；'.join(found)}", tag


def today_view(run_date: date, data_date: date, checked_at: datetime, result: dict, open_kinds: set,
               today: date, platform: str = "京东") -> dict:
    rows = []
    for kind in rules.SALES_KINDS:
        line, tag = _sales_row(kind, result.get(kind) or {}, kind in open_kinds)
        rows.append({"label": COMPARE[kind], "text": line, "tag": tag})
    stock = result.get("stock_out") or {}
    calendar_day = any(set((result.get(kind) or {}).get("skipped") or []) - {rules.LIST_ONLY}
                       for kind in rules.SALES_KINDS)
    line, tag = _stock_row(stock, calendar_day)
    rows.append({"label": "缺货", "text": line, "tag": tag})

    mom = result.get("sales_mom") or {}
    if mom.get("state") == "missing" and mom.get("latestDate"):
        source = "商品支付数据" if platform == rules.TMALL else "交易概况"
        parts = [f"数据到 {text.day(mom['latestDate'])}（{source}）"]
    else:
        parts = [f"数据到 {text.day(data_date)}"]
    if stock.get("dataDate"):
        parts.append(f"库存 {text.day(stock['dataDate'])}")
    local = _local(checked_at)
    return {
        "isToday": run_date == today, "checkDate": text.day(run_date),
        "checkedAtText": f"{text.day(local.date())} {local:%H:%M} 查过",
        "rows": rows, "footer": "；".join(parts),
    }


def _latest(issue_kind: str, evidence: dict) -> tuple[str, str]:
    """(“少 29%”, “数据到 12-24”) for the list; stock shows the snapshot date."""
    day = evidence.get("dataDate") or ""
    if issue_kind == "stock_out":
        available = evidence.get("available")
        value = f"可用 {'无记录' if available is None else available}"
        if evidence.get("turnoverDays") is not None:
            value += f"，能卖 {round(evidence['turnoverDays'])} 天"
        return value, f"库存 {_short_date(day)}" if day else ""
    return change(evidence.get("dropBp")), f"数据到 {_short_date(day)}" if day else ""


def _stock_title(issue, verdict: str | None) -> tuple[str, str]:
    title = f"{issue.object_key} {rules.short_name(issue.object_name)}"
    title += " 无库存可用" if verdict == "no_stock" else " 快断货"
    status, quantity = issue.evidence.get("planStatus"), issue.evidence.get("planQuantity")
    if status == "confirmed" and quantity:
        return title, f"备货计划已确认 {quantity}"
    return title, "备货计划是草稿" if status == "draft" else "没有备货计划"


def _sales_detail(kind: str, evidence: dict, platform: str) -> tuple[list, list, list]:
    found = [f"近 7 天{AMOUNT_LABEL[kind]} {rules.money(evidence.get('current'))}，"
             f"{BASE_LABEL[kind]} {rules.money(evidence.get('previous'))}，{change(evidence.get('dropBp'))}"]
    found.append("按发货额计算：吉客云正向发货额，没扣退款" if kind == "sales_yoy"
                 else f"按{rules.OVERVIEW_LABELS[platform]}计算")
    checked, unknown, price_only_current = [], [], False
    for cause in evidence.get("causes") or []:
        if cause["state"] != "ok":
            unknown.append(f"{cause['label']}：{cause['note']}")
            continue
        if cause["id"] == "products" and cause["lines"]:
            checked.append("少卖最多：" + "；".join(cause["lines"]))
        else:
            checked += [line.strip().removeprefix("· ") for line in text.cause_lines([cause], True)]
        if any("只有当前价" in line or "挂牌价无数据" in line for line in cause.get("lines") or []):
            price_only_current = True
    if price_only_current:
        unknown.append("价格只有当前挂牌价，看不到之前卖多少钱")
    if kind == "sales_yoy":
        unknown.insert(0, "访客、转化和推广没有去年的数据，上面是和前 7 天比")
    return found, checked, unknown


def _stock_detail(evidence: dict) -> tuple[list, list, list]:
    stock, plan, sold = text.stock_lines(evidence)
    head, separator, lead = stock.partition("，生产要 ")
    found = [head, *([f"生产要 {lead}"] if separator else []), plan]
    checked = [sold]
    if evidence.get("verdict") in STOCK_STATES:
        checked.append(f"广东仓监控状态：{STOCK_STATES[evidence['verdict']]}")
    return found, checked, ["清单外的货没有判断，也不当作正常", "近 30 天库存的逐日变化拿不到"]


def _history(issue, first: str) -> list[str]:
    lines = []
    for entry in issue.timeline:
        note = entry.get("note") or ""
        action = entry.get("action")
        if action == "found":
            note = f"发现，首次：{first}"
        elif action == "ignored":
            note = f"忽略：{note}"
        elif action == "closed":
            if str(note).strip() == "已有备货计划":
                note = "结案：已安排备货，已有备货计划（实际到货以库存恢复为准）"
            else:
                note = f"结案：{note}"
        lines.append(f"{_local(entry['at']):%m-%d %H:%M} {note}")
    return lines


def issue_view(issue, notice_status: str | None, today: date) -> dict:
    """Display fields of one issue, for both the open and the closed list."""
    active = issue.status == "open" or issue.suppressing
    closed_on = issue.evidence.get("closedOn")
    if active:
        end = today
    else:
        end = date.fromisoformat(closed_on) if closed_on else _local(issue.closed_at).date()
    latest, latest_date = _latest(issue.kind, issue.evidence)
    first, first_date = _latest(issue.kind, issue.first_evidence)
    if issue.kind == "stock_out":
        title, sub = _stock_title(issue, issue.evidence.get("verdict"))
        found, checked, unknown = _stock_detail(issue.evidence)
    else:
        title, sub = f"{COMPARE[issue.kind]}少卖", ""
        found, checked, unknown = _sales_detail(issue.kind, issue.evidence, issue.platform)
    notice = "sent" if issue.notified_at else (notice_status or "pending")
    label, tone = NOTICE[notice]
    ignored = issue.status == "ignored"
    mark_note = ""
    if issue.feedback and issue.feedback_at:
        mark_note = f"{issue.feedback_by} {_local(issue.feedback_at):%m-%d %H:%M} 标的"
    planned_closed = (
        not active
        and issue.status == "recovered"
        and str(issue.close_reason or "").strip() == "已有备货计划"
    )
    closed_latest = "已安排备货" if planned_closed else CLOSED_LABELS.get(issue.status, "已结案")
    closed_latest_date = "已有备货计划（实际到货以库存恢复为准）" if planned_closed else issue.close_reason
    return {
        "title": title, "sub": sub, "age": max(1, (end - issue.first_found_date).days + 1),
        "latest": latest if active else closed_latest,
        "latestDate": latest_date if active else closed_latest_date,
        "latestValue": latest, "latestValueDate": latest_date, "first": first, "firstDate": first_date,
        "next": text.day(issue.next_check_date) if active and issue.next_check_date else "—",
        "notice": notice, "noticeLabel": label, "noticeTone": tone,
        "ignored": ignored and issue.suppressing, "ignoreReason": issue.close_reason if ignored else "",
        "found": found, "checked": checked, "unknown": unknown,
        "summary": issue.first_evidence.get("summary") or "", "history": _history(issue, first),
        "markNote": mark_note,
    }
