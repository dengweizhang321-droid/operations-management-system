"""单店异常跟进：开问题、复查、结案、决定发什么、记下发没发到。

事实由 ``shop_followup_reads`` 在事务外读好传进来；本模块只写自己的三张表。每条提醒先记
``prepared``，钉钉受理后才改 ``sent`` 并在问题上写时间；明确没发出的下次再发，结果不明的
只对首次发现和结案补说一次。
"""
from __future__ import annotations

import hashlib
import logging
from datetime import date, datetime, timedelta

from django.db import connection, transaction
from django.db.models import Count, Q
from django.utils import timezone

from . import shop_followup_config, shop_followup_page as page_view, shop_followup_rules as rules, shop_followup_text as text
from .errors import WorkflowApiError
from .models import ShopFollowupCheck, ShopFollowupIssue, ShopFollowupNotice

logger = logging.getLogger(__name__)

SHANGHAI = rules.SHANGHAI
KIND_LABELS = {"sales_mom": "环比", "sales_yoy": "同比", "stock_out": "缺货"}
CLOSED_STATUSES = ("recovered", "corrected", "out_of_scope")
FAILED_REASON = "检查程序出错"
MESSAGE_BUDGET = 2500  # 几家店合起来算；钉钉单条上限 2800，留一点余量。
TIMELINE_LIMIT = 60


def _log(issue: ShopFollowupIssue, action: str, note: str, by: str = "系统") -> None:
    issue.timeline = [*issue.timeline, {"at": timezone.now().isoformat(), "action": action, "note": note,
                                        "by": by}][-TIMELINE_LIMIT:]


def _save(issue: ShopFollowupIssue) -> None:
    issue.updated_at = timezone.now()
    issue.save()


def _lock(store_key: str) -> None:
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"shop-followup:{store_key}"])


def _close(issue: ShopFollowupIssue, status: str, reason: str, check_date: date) -> None:
    issue.suppressing = False
    issue.next_check_date = None
    if issue.status != "open":
        # 忽略原因和操作人保留；结束时间记情况解除这天，已结案列表按它算 14 天。
        issue.closed_at = timezone.now()
        issue.evidence = {**issue.evidence, "closedOn": check_date.isoformat()}
        _log(issue, "closed", f"已忽略的问题情况解除：{reason}")
        return
    issue.status, issue.close_reason, issue.closed_at, issue.closed_by = status, reason, timezone.now(), "系统"
    issue.evidence = {**issue.evidence, "closedOn": check_date.isoformat()}
    _log(issue, "closed", reason)


def _sales_summary(result: dict, skipped: list, revision: str | None) -> dict:
    return {**result, "skipped": skipped, "revision": revision, "checkedAt": timezone.now().isoformat()}


def _sales_evidence(issue_kind: str, result: dict, facts: dict, data_date: date, earlier_prices: dict) -> dict:
    causes = rules.build_causes(issue_kind, facts, data_date, earlier_prices)
    return {**result, "causes": causes, "summary": text.summary_text(issue_kind, causes)}


def _recheck_correction(issue: ShopFollowupIssue, data: dict, today: dict, drop: int, check_date: date) -> bool:
    """The first day that met the rule is recomputed when its data was imported again.

    Returns True when the correction has to wait for today's data; nothing is recorded as seen then.
    """
    first = rules.window(issue.kind, data, issue.first_data_date, drop)
    seen = issue.evidence.get("recheckDigest") or issue.first_evidence.get("digest")
    if first["state"] != "done" or first["digest"] == seen:
        return False
    if not first["met"] and issue.status == "open" and today["state"] == "missing":
        return True
    issue.evidence = {**issue.evidence, "recheckDigest": first["digest"]}
    _log(issue, "updated", f"{text.day(issue.first_data_date)}前后的数据重新导入过，金额有变化")
    if first["met"] or issue.status != "open" or today["state"] != "done":
        return False
    note = f"更正：{text.day(issue.first_data_date)}的数据重新导入过。按新数据，当时没有少卖到门槛，"
    kept = today["met"]
    if not kept:
        note += "这个问题撤销。"
        _close(issue, "corrected", "数据更正", check_date)
    issue.evidence = {**issue.evidence, "pendingCorrection": {
        "key": f"correction:{issue.id}:{issue.first_data_date.isoformat()}", "text": note, "kept": kept}}
    return False


def _recheck_sales(issue, today: dict, data: dict, facts: dict, config: dict, check_date: date,
                   data_date: date, earlier_prices: dict) -> date | None:
    """Returns the data day on which this run's catch-up found the issue recovered, if it did."""
    recovered_on = None
    drop, recovery = config["rules"]["dropPercent"], config["rules"]["recoveryDays"]
    issue.last_checked_date, issue.next_check_date = check_date, check_date + timedelta(days=1)
    if today["state"] == "missing":
        issue.evidence = {**issue.evidence, "lastNote": "；".join(today["missing"])}
    waiting = _recheck_correction(issue, data, today, drop, check_date)
    # 更正还没处理时也不推进复查，免得问题先按“已恢复”结掉。
    if not waiting and (issue.status == "open" or issue.suppressing):
        outcome = rules.walk(issue.kind, data, issue.last_data_date, data_date, drop, recovery)
        if outcome["lastMet"]:
            issue.last_met_date = outcome["lastMet"]
        if outcome["lastJudged"]:
            issue.last_data_date = outcome["lastJudged"]
        if today["state"] == "done":
            keep = {key: issue.evidence[key] for key in ("recheckDigest", "pendingCorrection", "closedOn")
                    if key in issue.evidence}
            issue.evidence = {**_sales_evidence(issue.kind, today, facts, data_date, earlier_prices), **keep}
            issue.clear_streak = rules.not_met_streak(issue.kind, data, data_date, drop)
        if outcome["recoveredOn"]:
            recovered_on = outcome["recoveredOn"]
            _close(issue, "recovered", f"连续 {recovery} 天没再低于门槛", check_date)
    issue.version += 1
    _save(issue)
    return recovered_on


def _recheck_stock(issue, product: dict, previous: dict | None, data_date: date, check_date: date,
                   config: dict) -> None:
    recovery = config["rules"]["recoveryDays"]
    verdict = product["verdict"]
    issue.last_checked_date, issue.next_check_date = check_date, check_date + timedelta(days=1)
    if verdict == "removed":
        _close(issue, "out_of_scope", "已移出监控清单，不再判断", check_date)
    elif verdict == "manual_healthy":
        _close(issue, "out_of_scope", "清单里人工标为库存健康，不再判断", check_date)
    elif verdict != "unknown":
        newer = data_date > issue.last_data_date
        before = issue.evidence.get("verdict")
        evidence = {**product, "dataDate": data_date.isoformat()}
        if "pendingCorrection" in issue.evidence:
            evidence["pendingCorrection"] = issue.evidence["pendingCorrection"]
        if verdict in ("no_stock", "urgent"):
            issue.clear_streak, issue.last_met_date = 0, data_date
            if before == "urgent" and verdict == "no_stock" and issue.status == "open":
                _log(issue, "worse", "紧急补货变成无库存可用")
                evidence["pendingCorrection"] = {
                    "key": f"correction:{issue.id}:{data_date.isoformat()}",
                    "text": f"情况变重：{issue.object_key} {text.short_name(issue.object_name)} 现在广东仓无库存可用。"}
        elif newer:
            # 上一个快照也正常才算连续；中间漏查一天不影响。
            ok = previous is not None and previous.get("verdict") in ("normal", "planned")
            issue.clear_streak = issue.clear_streak + 1 if ok else 1
        issue.evidence = evidence
        issue.object_name = (product.get("name") or issue.object_name)[:200]
        if newer:
            issue.last_data_date = data_date
            if verdict in ("normal", "planned") and issue.clear_streak >= recovery:
                planned = "planned" in (verdict, (previous or {}).get("verdict"))
                _close(issue, "recovered", "已有备货计划" if planned else "库存恢复", check_date)
    issue.version += 1
    _save(issue)


def _open_issue(shop: dict, kind: str, key: str, name: str, check_date: date, data_date: date,
                evidence: dict) -> ShopFollowupIssue:
    issue = ShopFollowupIssue(
        store_key=shop["storeKey"], platform=shop["platform"], shop_name=shop["shopName"], kind=kind,
        object_key=key, object_name=(name or "")[:200], first_found_date=check_date, first_data_date=data_date,
        last_met_date=data_date, last_data_date=data_date, last_checked_date=check_date,
        next_check_date=check_date + timedelta(days=1), evidence=evidence, first_evidence=evidence)
    _log(issue, "found", f"数据日 {text.day(data_date)}首次成立")
    issue.save()
    return issue


def _previous_stock(store_key: str, check_date: date, data_date: str) -> dict:
    """Product verdicts of the last earlier snapshot."""
    for row in ShopFollowupCheck.objects.filter(store_key=store_key, run_date__lt=check_date).order_by("-run_date")[:14]:
        stock = row.result.get("stock_out") or {}
        if stock.get("state") == "done" and stock.get("dataDate") and stock["dataDate"] < data_date:
            return stock.get("products") or {}
    return {}


def _earlier_prices(store_key: str, check_date: date) -> dict:
    row = ShopFollowupCheck.objects.filter(store_key=store_key, run_date=check_date - timedelta(days=7)).first()
    return (row.result.get("prices") or {}) if row else {}


def _evaluate_shop(shop: dict, facts: dict, config: dict, check_date: date) -> tuple[dict, set]:
    """Update issues and the daily check row. Returns (result, keys that met the rule today)."""
    data_date = check_date - timedelta(days=1)
    drop = config["rules"]["dropPercent"]
    store_key = shop["storeKey"]
    facts = {**facts, "hasPromotion": shop.get("hasPromotion", True), "platform": shop["platform"]}
    row = ShopFollowupCheck.objects.select_for_update().filter(store_key=store_key, run_date=check_date).first()
    result = dict(row.result) if row else {}
    active = {(issue.kind, issue.object_key): issue for issue in ShopFollowupIssue.objects.select_for_update()
              .filter(Q(status="open") | Q(suppressing=True), store_key=store_key)}
    data = rules.sales_series(facts)
    skips = shop_followup_config.calendar_skips(config["calendar"], data_date)
    earlier_prices = _earlier_prices(store_key, check_date)
    list_only = set(shop.get("listOnly") or [])
    blocked = {kind: skips[key] + ([rules.LIST_ONLY] if kind in list_only else [])
               for kind, key in (("sales_mom", "mom"), ("sales_yoy", "yoy"))}

    for kind in rules.SALES_KINDS:
        if (result.get(kind) or {}).get("state") in ("done", "not_comparable"):
            continue  # 13:00 查完的，18:00 不再查。
        today = rules.window(kind, data, data_date, drop)
        issue = active.get((kind, ""))
        recovered_on = None
        if issue:
            recovered_on = _recheck_sales(issue, today, data, facts, config, check_date, data_date, earlier_prices)
        # 漏跑补算：旧问题在早几天就结案了，今天又成立的要当新问题，和天天跑一致。
        reopen = recovered_on is not None and recovered_on < data_date
        if (not issue or reopen) and today["state"] == "done" and today["met"] and not blocked[kind]:
            _open_issue(shop, kind, "", "", check_date, data_date,
                        _sales_evidence(kind, today, facts, data_date, earlier_prices))
        source = facts.get("netshop" if kind == "sales_mom" else "sales") or {}
        result[kind] = _sales_summary(today, blocked[kind], source.get("revision"))

    earlier = result.get("stock_out") or {}
    if earlier.get("state") != "done" or rules.unknown_codes(earlier):  # 有判断不了的货品时，后一次再查。
        inventory = facts.get("inventory") or {}
        snapshot = (inventory.get("sync") or {}).get("inventoryAsOf")
        tracked = {key for kind, key in active if kind == "stock_out"}
        stock = rules.stock_window(facts, check_date, data_date, tracked)
        if stock["state"] == "done":
            current_date = date.fromisoformat(snapshot)
            previous = _previous_stock(store_key, check_date, snapshot)
            for code, product in stock["products"].items():
                issue = active.get(("stock_out", code))
                if issue:
                    _recheck_stock(issue, product, previous.get(code), current_date, check_date, config)
                elif product["verdict"] in ("no_stock", "urgent") and "stock_out" not in list_only:
                    _open_issue(shop, "stock_out", code, product["name"], check_date, current_date,
                                {**product, "dataDate": snapshot})
        if stock["state"] == "done" or earlier.get("state") != "done":
            stock["listOnly"] = "stock_out" in list_only
            stock["checkedAt"] = timezone.now().isoformat()
            stock["netshopRevision"] = (facts.get("netshop") or {}).get("revision")
            result["stock_out"] = stock

    prices = rules.top_prices(facts, config["rules"]["topSkuCount"])
    if prices:
        result["prices"] = prices
    result["calendarWarnings"] = skips["warnings"]
    # 个别货品判断不了（长期没填生产周期等）不算当天缺数。
    complete = all(result[kind].get("state") in rules.CHECKED_STATES for kind in KIND_LABELS)
    if row:
        row.attempts += 1
        row.data_date, row.complete, row.result, row.checked_at = data_date, complete, result, timezone.now()
        row.save()
    else:
        ShopFollowupCheck.objects.create(store_key=store_key, platform=shop["platform"], shop_name=shop["shopName"],
                                         run_date=check_date, data_date=data_date, complete=complete, result=result)
    met = {(kind, "") for kind in rules.SALES_KINDS if result[kind].get("met")}
    met |= {("stock_out", code) for code, product in (result["stock_out"].get("products") or {}).items()
            if product["verdict"] in ("no_stock", "urgent")}
    return result, met


# ---- 通知 ----

def _attempt(item_key: str, purpose: str, check_date: date) -> tuple[int, bool] | None:
    """(attempt number, is a repeat after an unknown outcome), or None when it must not be sent."""
    history = list(ShopFollowupNotice.objects.filter(item_key=item_key).order_by("attempt"))
    if not history:
        return 1, False
    latest = history[-1]
    if latest.status == "not_sent":
        return latest.attempt + 1, False
    if (latest.status == "unknown" and purpose in ("first", "closed") and latest.check_date < check_date
            and sum(item.status == "unknown" for item in history) < 2):
        return latest.attempt + 1, True
    return None


def _week(value: date) -> tuple[int, int]:
    return tuple(value.isocalendar()[:2])


def _first_reported(issue: ShopFollowupIssue) -> date:
    row = ShopFollowupNotice.objects.filter(issue=issue, purpose="first", status="sent").order_by("-attempt").first()
    return row.check_date if row else timezone.localtime(issue.notified_at, SHANGHAI).date()


def _closed_on(issue: ShopFollowupIssue) -> date:
    value = issue.evidence.get("closedOn")
    return date.fromisoformat(value) if value else timezone.localtime(issue.closed_at, SHANGHAI).date()


RANKS = {"correction": 3, "remind": 4, "closed": 5, "weekly": 6, "unknown": 7}
NOTICE_PATH = "智能管理系统 → 自动化中心 → 问题跟进"


def _rank(purpose: str, issue) -> int:
    """越小越急：无库存 > 销售下滑 > 紧急补货 > 更正和变重 > 第 7 天提醒 > 结案 > 周一那句 > 判断不了。"""
    if purpose != "first":
        return RANKS[purpose]
    if issue.kind != "stock_out":
        return 1
    return 0 if issue.evidence.get("verdict") == "no_stock" else 2


def _item(shop: dict, purpose: str, key: str, attempt: tuple, check_date: date, issue=None, **extra) -> dict:
    return {
        "purpose": purpose, "issue": issue, "shops": [shop["shopName"]], "repeat": attempt[1],
        "since": issue.first_found_date if issue else check_date,
        "notices": [{"key": key, "attempt": attempt[0], "issue": issue, "store": shop["storeKey"],
                     "purpose": purpose}], **extra,
    }


def _candidates(shop: dict, result: dict, met: set, config: dict, check_date: date, final: bool) -> list[dict]:
    """Everything due now, in message order, each with its full / no-product / short wording."""
    store_key = shop["storeKey"]
    due: dict[str, list] = {key: [] for key in ("first", "other")}

    def add(group, purpose, key, issue=None, *, full=None, plain=None, short=None, rank=None, merge=None):
        attempt = _attempt(key, purpose, check_date)
        if not attempt:
            return
        if issue and issue.kind == "stock_out":
            # 同一货品几家店都要说时只写一次。两个平台的金额口径不同，分开写。
            merge = (purpose, issue.object_key, shop["platform"])
        due[group].append(_item(
            shop, purpose, key, attempt, check_date, issue, merge=merge,
            rank=_rank(purpose, issue) if rank is None else rank,
            full=full, plain=plain or full, short=short or full))

    issues = ShopFollowupIssue.objects.filter(
        Q(status="open") | Q(status__in=CLOSED_STATUSES, notified_at__isnull=False), store_key=store_key,
    ).order_by("kind", "first_found_date", "object_key")
    for issue in issues:
        age = (check_date - issue.first_found_date).days + 1
        identity = (issue.kind, issue.object_key)
        # 当天这一项数据没到就什么都不发（包括补发），不带旧证据出去；数据到了那次再发。
        if result[issue.kind].get("state") not in ("done", "not_covered"):
            continue
        if issue.notified_at is None:
            if issue.status == "open" and identity in met:
                add("first", "first", f"first:{issue.id}", issue, full=text.first_block(issue, True),
                    plain=text.first_block(issue, False), short=text.first_short(issue))
            continue
        correction = issue.evidence.get("pendingCorrection")
        if correction:
            line = correction["text"]
            if correction.get("kept"):
                line += "但现在仍低于门槛，问题保留。" if identity in met else "问题先保留，连续两天不低于门槛才结案。"
            product = (result[issue.kind].get("products") or {}).get(issue.object_key) or {}
            # “情况变重”只在今天仍无库存时才说。
            if issue.kind != "stock_out" or product.get("verdict") == "no_stock":
                add("other", "correction", correction["key"], issue, full=[line])
        if issue.status == "open":
            if issue.kind == "sales_yoy":
                if _week(_first_reported(issue)) < _week(check_date):
                    year, week = _week(check_date)
                    add("other", "weekly", f"weekly:{store_key}:{year}-W{week:02d}", None,
                        full=text.weekly_block(issue, age))
            elif age >= config["rules"]["reminderAfterDays"] and identity in met:
                block = text.remind_block(issue, age)
                add("other", "remind", f"remind:{issue.id}", issue, full=block,
                    short=[block[0], block[-1]] if issue.kind == "stock_out" else block)
        elif issue.status != "corrected" and issue.recovery_notified_at is None and identity not in met:
            closed_date = _closed_on(issue)
            if ShopFollowupIssue.objects.filter(store_key=store_key, kind=issue.kind, object_key=issue.object_key,
                                                first_found_date__gte=closed_date).exclude(pk=issue.pk).exists():
                continue  # 同一对象后来又开了新问题，不再回头说旧的已结案。
            # 同比的恢复跟着周一汇总说。
            if issue.kind != "sales_yoy" or check_date.weekday() == 0 or _week(closed_date) < _week(check_date):
                age = (closed_date - issue.first_found_date).days + 1
                add("other", "closed", f"closed:{issue.id}", issue, full=text.closed_block(issue, age))

    # 判断不了的货品每个货号、每种原因只说一次，之后只在页面显示；没发出去的下次补。
    if final:
        for code in rules.unknown_codes(result["stock_out"]):
            product = result["stock_out"]["products"][code]
            key = f"unknown:{code}:{product.get('unknownReason') or '资料不全'}"
            add("other", "missing", key, None, full=[text.unknown_line(code, product)], rank=RANKS["unknown"],
                merge=key)

    missing = {KIND_LABELS[kind]: result[kind]["missing"] for kind in KIND_LABELS
               if result[kind].get("state") == "missing"}
    if result["calendarWarnings"]:
        missing["日期表"] = result["calendarWarnings"]
    attempt = _attempt(f"missing:{store_key}:{check_date.isoformat()}", "missing", check_date) if final and missing else None
    if attempt:
        checked = [label for kind, label in KIND_LABELS.items()
                   if label not in missing and result[kind].get("state") != "not_covered"]
        # 13:00 已经报过新问题的，这里不能说“没有新问题”。
        found_today = due["first"] or ShopFollowupIssue.objects.filter(
            store_key=store_key, first_found_date=check_date).exists()
        due["other"].append(_item(
            shop, "missing", f"missing:{store_key}:{check_date.isoformat()}", attempt, check_date, keep=True,
            missing=missing, checked=checked, foundToday=bool(found_today), rank=0, merge=None))
    return [*due["first"], *due["other"]]


def _failure_reason(shop: dict) -> str:
    """这家没查成的原因，写进当天的记录和页面。"""
    return f"配置写错：{shop['configError']}" if "configError" in shop else FAILED_REASON


def _config_key(scope: str, period: str, reason: str) -> str:
    """配置错误的通知记录键：同一段时间里同一个原因只专门说一次，原因变了马上再说。"""
    return f"config:{scope}:{period}:{hashlib.sha256(reason.encode('utf-8')).hexdigest()[:12]}"


def _failure_items(shop: dict, result: dict, check_date: date, final: bool, daily: bool) -> list[dict]:
    """某家店没查成时消息里要看得见：检查出错在当天最后一次说，配置写错当天第一次检查就说。"""
    broken = shop.get("configError")
    key = f"missing:{shop['storeKey']}:{check_date.isoformat()}"
    if broken:  # 每周专门说一次（``daily``：一家都没查时每天）；单独记，改好后当天的缺数提醒还能照发。
        year, week = _week(check_date)
        period = check_date.isoformat() if daily else f"{year}-W{week:02d}"
        key = _config_key(shop["storeKey"], period, broken)
    attempt = _attempt(key, "missing", check_date) if final or broken else None
    if not attempt:
        return []
    reason = _failure_reason(shop)
    lost = [label for kind, label in KIND_LABELS.items() if result[kind].get("missing") == [reason]]
    if broken:
        done = ("复查没做，上次查到的结果保留" if not lost else
                "今天没查" if len(lost) == len(KIND_LABELS) else f"{'、'.join(lost)}今天没查")
        note = f"配置写错，{done}。{broken}"
    else:
        note = ("复查时检查出错，上次查到的结果保留" if not lost else
                "检查出错，今天没结果" if len(lost) == len(KIND_LABELS) else f"检查出错，{'、'.join(lost)}今天没结果")
    return [_item(shop, "missing", key, attempt, check_date, keep=True, failed=note, missing={}, checked=[],
                  foundToday=False, rank=0, merge=None)]


def _record_failure(shop: dict, check_date: date) -> dict:
    """这家的改动已经回退；另记一行“没查完”，已查完的保留，页面看得见，18:00 会重查。"""
    store_key = shop["storeKey"]
    row = ShopFollowupCheck.objects.select_for_update().filter(store_key=store_key, run_date=check_date).first()
    result = dict(row.result) if row else {}
    for kind in KIND_LABELS:
        if (result.get(kind) or {}).get("state") not in rules.CHECKED_STATES:
            result[kind] = {"state": "missing", "missing": [_failure_reason(shop)], "met": False, "products": {},
                            "coverage": None, "dataDate": None}
    result.setdefault("calendarWarnings", [])
    complete = all(result[kind]["state"] in rules.CHECKED_STATES for kind in KIND_LABELS)
    ShopFollowupCheck.objects.update_or_create(
        store_key=store_key, run_date=check_date, create_defaults={
            "platform": shop["platform"], "shop_name": shop["shopName"], "data_date": check_date - timedelta(days=1),
            "complete": complete, "result": result},
        defaults={"complete": complete, "result": result, "checked_at": timezone.now()})
    return result


def _merge(entries: list) -> list[dict]:
    """同一货品几家店都要说时只写一次，各店的通知记录照建。"""
    merged: list[dict] = []
    seen: dict = {}
    for index, entry in enumerate(entries):
        for item in entry["items"]:
            item = {**item, "entry": index}
            first = seen.get(item["merge"]) if item["merge"] else None
            if first is None:
                merged.append(item)
                if item["merge"]:
                    seen[item["merge"]] = item
                continue
            keys = {notice["key"] for notice in first["notices"]}
            first["shops"] = [*first["shops"], *item["shops"]]
            first["notices"] = [*first["notices"], *(n for n in item["notices"] if n["key"] not in keys)]
            first["repeat"] = first["repeat"] or item["repeat"]
    for item in merged:
        if item["issue"] and len(item["notices"]) > 1:  # 几家店缺同一个货：那一行写合计。
            evidences = [notice["issue"].evidence for notice in item["notices"]]
            own, combined = text.stock_sales_line(evidences[:1]), text.stock_sales_line(evidences)
            for level in ("full", "plain", "short"):
                item[level] = [combined if line == own else line for line in item[level]]
    return merged


def _message(entries: list, items: list, chosen: list, level: str, scheduled: datetime, final: bool) -> str:
    local = scheduled.astimezone(SHANGHAI)
    stamp = f"数据到 {text.day(local.date() - timedelta(days=1))}，{text.day(local.date())} {local:%H:%M} 检查"
    next_day = text.day(local.date() + timedelta(days=1))
    multi = len(entries) > 1
    firsts = sum(item["purpose"] == "first" for item in chosen)
    if multi:
        platforms = {entry["shop"]["platform"] for entry in entries}
        kind = f"{platforms.pop()}店" if len(platforms) == 1 else "店"
        lines = [f"【问题跟进】{len(entries)} 家{kind}", stamp + (f"。发现 {firsts} 个新问题" if firsts else "")]
    else:
        lines = [f"【问题跟进】{entries[0]['shop']['shopName']}", stamp]
        if firsts:
            lines += ["", f"发现 {firsts} 个新问题"]
    number, summarized = 0, False
    for index, entry in enumerate(entries):
        own = [item for item in chosen if item["entry"] == index and not (multi and item.get("keep"))]
        if not own:
            continue
        if multi:
            lines += ["", entry["shop"]["shopName"]]
        for item in own:
            block = ([item["failed"]] if item.get("failed")
                     else text.missing_block(item["missing"], item["checked"], item["foundToday"]) if item.get("keep")
                     else list(item[level]))
            if item["purpose"] == "first":
                number += 1
                block[0] = f"{number}. {block[0]}"
            if item["repeat"]:
                block.insert(0, text.RESEND)
            if not multi:
                lines.append("")
            lines += block
            if len(item["shops"]) > 1:
                lines.append(f"涉及：{'、'.join(text.brief_shop(name) for name in item['shops'])}")
            # 一条消息只放一段小结，跟在第一个销售问题下面。
            if not summarized and item["purpose"] == "first" and item["issue"].kind != "stock_out":
                lines.append(f"小结：{item['issue'].evidence['summary']}")
                summarized = True
        stock = entry["result"]["stock_out"]
        if multi and stock.get("state") in ("done", "not_covered"):
            lines.append(text.coverage_line(stock))
    if multi:
        gaps = text.gap_lines([item for item in chosen if item.get("keep")], len(entries))
        if gaps:
            lines += ["", *gaps]
    if len(chosen) < len(items):
        lines += ["", f"还有 {len(items) - len(chosen)} 条没放下，下次检查时发。"]
    if multi:
        mentioned = {name for item in items for name in item["shops"]}
        others = [entry for entry in entries if entry["shop"]["shopName"] not in mentioned]
        quiet = [entry["shop"]["shopName"] for entry in others if entry["complete"]]
        broken = [entry["shop"]["shopName"] for entry in others if "configError" in entry["shop"]]
        waiting = [entry["shop"]["shopName"] for entry in others
                   if not entry["complete"] and "configError" not in entry["shop"]]
        if quiet:
            lines += ["", f"没有新情况：{'、'.join(quiet)}"]
        if broken:  # 这周已经说过原因的，别的消息里带一行。
            lines += ["", f"配置写错，没查：{'、'.join(broken)}"]
        if waiting and not final:
            lines += ["", f"还没查完（18:00 再查）：{'、'.join(waiting)}"]
        lines += ["", f"{next_day}复查。明细、处理和标记：{NOTICE_PATH}"]
    else:
        stock = entries[0]["result"]["stock_out"]
        if stock.get("state") in ("done", "not_covered"):
            lines += ["", text.coverage_line(stock)]
        lines.append(f"{next_day}复查。处理或标记：{NOTICE_PATH}")
    return "\n".join(lines)


def _compose(entries: list, scheduled: datetime, final: bool) -> tuple[str, list]:
    """一次检查一条消息。放不下时依次：去掉商品行、全部短写法、从最不急的开始去掉整条。

    没放进去的不建通知记录，下次检查照样是待发。缺数和出错的行永远保留。
    """
    items = _merge(entries)
    if not items:
        return "", []
    levels = ["full", "plain", "short"]
    # 几家店合在一条里时，新的销售问题超过一个就用短写法。
    if len(entries) > 1 and sum(item["purpose"] == "first" and item["rank"] == 1 for item in items) >= 2:
        levels = ["short"]
    chosen = list(items)
    for level in levels:
        message = _message(entries, items, chosen, level, scheduled, final)
        if len(message) <= MESSAGE_BUDGET:
            return message, chosen
    while len(message) > MESSAGE_BUDGET:
        droppable = [item for item in chosen if not item.get("keep")]
        if len(droppable) <= 1:
            break
        chosen.remove(max(droppable, key=lambda item: (item["rank"], item["since"], item["entry"])))
        message = _message(entries, items, chosen, levels[-1], scheduled, final)
    return message, chosen


def _stamp(notice: ShopFollowupNotice) -> None:
    """The channel accepted the message: only now do the issue timestamps move."""
    now = timezone.now()
    notice.status, notice.settled_at = "sent", now
    notice.save(update_fields=["status", "settled_at"])
    if notice.purpose == "weekly":
        ShopFollowupIssue.objects.filter(store_key=notice.store_key, kind="sales_yoy", status="open").update(
            weekly_noted_date=notice.check_date, updated_at=now)
        return
    issue = ShopFollowupIssue.objects.select_for_update().filter(id=notice.issue_id).first()
    if not issue:
        return
    if notice.purpose == "first":
        issue.notified_at = now
        # 首次消息写的就是最新情况，之前攒下的更正已经不用再说。
        issue.evidence = {key: value for key, value in issue.evidence.items() if key != "pendingCorrection"}
    elif notice.purpose == "remind":
        issue.reminded_at = now
    elif notice.purpose == "closed":
        issue.recovery_notified_at = now
    elif notice.purpose == "correction":
        issue.evidence = {key: value for key, value in issue.evidence.items() if key != "pendingCorrection"}
        if issue.status == "corrected":
            issue.recovery_notified_at = now
    _log(issue, "notified", {"first": "首次提醒已发", "remind": "第 7 天提醒已发", "closed": "结案通知已发",
                             "correction": "更正通知已发"}[notice.purpose])
    _save(issue)


def reconcile(deliveries: list) -> None:
    """Correct notices with what the schedule table finally recorded for earlier runs."""
    for delivery in deliveries:
        pending = ShopFollowupNotice.objects.select_for_update().filter(
            run_id=delivery["runId"], status__in=("prepared", "unknown"))
        for notice in pending:
            if delivery["status"] == "sent":
                _stamp(notice)
            elif delivery["status"] in ("failed", "denied"):
                notice.status, notice.settled_at = "not_sent", timezone.now()
                notice.save(update_fields=["status", "settled_at"])
            elif delivery["status"] == "unknown":
                notice.status = "unknown"
                notice.save(update_fields=["status"])
    ShopFollowupNotice.objects.filter(status="prepared", created_at__lt=timezone.now() - timedelta(hours=24)).update(
        status="unknown")


def settle(run_id: str) -> dict:
    notices = list(ShopFollowupNotice.objects.select_for_update().filter(run_id=run_id, status="prepared"))
    for notice in notices:
        _stamp(notice)
    return {"sent": len(notices)}


def check(run_id: str, scheduled: datetime, deliveries: list, sources: dict) -> dict:
    """Evaluate every configured shop and prepare the notices of this run. Call inside a transaction."""
    local = scheduled.astimezone(SHANGHAI)
    check_date = local.date()
    try:
        config = shop_followup_config.load()
    except shop_followup_config.FollowupConfigError as error:
        # 一家都查不了时不能不出声：发一条只说原因的消息，改好前每天发一次。
        reconcile(deliveries)
        key = _config_key("all", check_date.isoformat(), str(error))
        attempt = _attempt(key, "missing", check_date)
        if not attempt:
            return {"noticeCount": 0, "text": "", "stores": []}
        ShopFollowupNotice.objects.create(item_key=key, attempt=attempt[0], run_id=run_id, store_key="all",
                                          purpose="missing", check_date=check_date)
        return {"noticeCount": 1, "text": text.config_broken(local, str(error)), "stores": []}
    retry_hour, retry_minute = (int(part) for part in config["rules"]["retryTime"].split(":"))
    final = (local.hour, local.minute) >= (retry_hour, retry_minute)
    for shop in config["shops"]:
        _lock(shop["storeKey"])
    reconcile(deliveries)

    # 每家都配置写错时一家都没查，和公共配置坏了一样每天说。
    none_checked = all("configError" in shop for shop in config["shops"])
    entries, stores, failures = [], [], []
    for shop in config["shops"]:
        facts = sources.get(shop["storeKey"]) or {"netshop": None, "sales": None, "inventory": None}
        failed = "configError" in shop
        if not failed:
            try:
                with transaction.atomic():  # 一家店出错只回退这家；文字也在里面备好。
                    result, met = _evaluate_shop(shop, facts, config, check_date)
                    items = _candidates(shop, result, met, config, check_date, final)
            except Exception as error:
                logger.exception("shop followup evaluation failed: %s", shop["storeKey"])
                failures.append(error)
                failed = True
        if failed:
            with transaction.atomic():
                result = _record_failure(shop, check_date)
                items = _failure_items(shop, result, check_date, final, none_checked)
        complete = not failed and all(result[kind].get("state") != "missing" for kind in KIND_LABELS)
        stores.append({"storeKey": shop["storeKey"], "complete": complete, **({"failed": True} if failed else {})})
        entries.append({"shop": shop, "result": result, "items": items, "complete": complete})
    # 全部出错时先记执行失败、稍后重查；当天最后一次仍全错，要在群里说出来。
    if failures and len(failures) == len(config["shops"]) and not final:
        raise failures[0]
    message, chosen = _compose(entries, scheduled, final)
    count = 0
    for item in chosen:
        for notice in item["notices"]:
            ShopFollowupNotice.objects.create(
                item_key=notice["key"], attempt=notice["attempt"], run_id=run_id, issue=notice["issue"],
                store_key=notice["store"], purpose=notice["purpose"], check_date=check_date)
            count += 1
    return {"noticeCount": count, "text": message, "stores": stores}


# ---- 页面 ----

def _issue_for_write(issue_id, version) -> ShopFollowupIssue:
    issue = ShopFollowupIssue.objects.select_for_update().filter(id=issue_id).first()
    if not issue:
        raise WorkflowApiError("问题记录不存在", code="not_found", status=404)
    if type(version) is not int or issue.version != version:
        raise WorkflowApiError("这条问题刚被改过，请刷新后再操作", code="version_conflict", status=409)
    return issue


def ignore(issue_id, version, reason, actor: str) -> dict:
    reason = reason.strip() if isinstance(reason, str) else ""
    if not 2 <= len(reason) <= 200:
        raise WorkflowApiError("忽略原因必填，2 到 200 字", code="invalid_request", status=400)
    issue = _issue_for_write(issue_id, version)
    if issue.status != "open":
        raise WorkflowApiError("只能忽略没结案的问题", code="version_conflict", status=409)
    issue.status, issue.suppressing = "ignored", True
    issue.close_reason, issue.closed_by, issue.closed_at = reason, actor[:320], timezone.now()
    issue.version += 1
    _log(issue, "ignored", reason, actor)
    _save(issue)
    return serialize(issue)


def resume(issue_id, version, actor: str) -> dict:
    issue = _issue_for_write(issue_id, version)
    if issue.status != "ignored" or not issue.suppressing:
        raise WorkflowApiError("只能恢复已忽略且情况还在的问题", code="version_conflict", status=409)
    issue.status, issue.suppressing = "open", False
    issue.close_reason, issue.closed_by, issue.closed_at = "", "", None
    issue.next_check_date = timezone.localdate() + timedelta(days=1)
    # 通知时间只在钉钉受理后写：已发过首次通知的不会再发，从没发出去的下次按首次补发。
    issue.version += 1
    _log(issue, "resumed", "恢复跟进", actor)
    _save(issue)
    return serialize(issue)


def feedback(issue_id, version, value, actor: str) -> dict:
    if value not in ("useful", "useless"):
        raise WorkflowApiError("反馈只能是有用或没用", code="invalid_request", status=400)
    issue = _issue_for_write(issue_id, version)
    issue.feedback, issue.feedback_by, issue.feedback_at = value, actor[:320], timezone.now()
    issue.version += 1
    _log(issue, "feedback", "标记有用" if value == "useful" else "标记没用", actor)
    _save(issue)
    return serialize(issue)


def serialize(issue: ShopFollowupIssue, notice_status: str | None = None) -> dict:
    return {
        "id": str(issue.id), "version": issue.version, "kind": issue.kind, "status": issue.status,
        "suppressing": issue.suppressing, "firstFoundDate": issue.first_found_date.isoformat(),
        "feedback": issue.feedback,
        **page_view.issue_view(issue, notice_status, timezone.localdate()),
    }


def overview(store_key: str, view: str, page: int, page_size: int) -> dict:
    config = shop_followup_config.load()
    keys = [shop["storeKey"] for shop in config["shops"]]
    still_open = Q(status="open") | Q(suppressing=True)
    every = ShopFollowupIssue.objects.filter(store_key__in=keys)
    open_counts = dict(every.filter(still_open).values_list("store_key").annotate(total=Count("id")))
    stores = [{"storeKey": shop["storeKey"], "shopName": shop["shopName"],
               "openCount": open_counts.get(shop["storeKey"], 0)} for shop in config["shops"]]
    store_key = store_key or (stores[0]["storeKey"] if stores else "")
    check_row = ShopFollowupCheck.objects.filter(store_key=store_key).order_by("-run_date").first()
    since = timezone.now() - timedelta(days=14)
    today = timezone.localdate()
    scoped = ShopFollowupIssue.objects.filter(store_key=store_key)
    active = scoped.filter(still_open)
    queryset = active if view == "open" else scoped.exclude(still_open).filter(closed_at__gte=since)
    total = queryset.count()
    issues = list(queryset.order_by("first_found_date", "kind", "object_key")[(page - 1) * page_size:page * page_size])
    latest_first = {}
    for notice in ShopFollowupNotice.objects.filter(issue__in=issues, purpose="first").order_by("attempt"):
        latest_first[notice.issue_id] = notice.status
    recently = still_open | Q(closed_at__gte=since)

    def marks(issues) -> dict:
        counted = dict(issues.exclude(feedback="").values_list("feedback").annotate(total=Count("id")))
        return {"useful": counted.get("useful", 0), "useless": counted.get("useless", 0)}

    def stats(issues) -> dict:
        recent = issues.filter(recently)
        return {**marks(recent), "unmarked": recent.filter(feedback="").count()}

    warnings = shop_followup_config.calendar_skips(config["calendar"], today)["warnings"]
    broken = [f"{shop['shopName']} 配置写错，没有检查：{shop['configError']}"
              for shop in config["shops"] if "configError" in shop]
    return {
        "stores": stores, "storeKey": store_key,
        "today": None if not check_row else {
            "complete": check_row.complete,
            **page_view.today_view(check_row.run_date, check_row.data_date, check_row.checked_at, check_row.result,
                                   set(active.values_list("kind", flat=True)), today, check_row.platform)},
        "issues": [serialize(issue, latest_first.get(issue.id)) for issue in issues],
        "openCount": active.count(),
        "pagination": {"page": page, "pageSize": page_size, "total": total,
                       "truncated": page * page_size < total},
        "feedbackStats": stats(scoped),
        # 试跑可能超过 14 天，合计另给“开始至今”标过的条数。
        "allStoresStats": None if len(keys) < 2 else {"shops": len(keys), **stats(every), "allTime": marks(every)},
        # 日期表缺年份时的页面文字。
        "warnings": broken + [value.replace("日期表缺少 ", "日期表还没填 ").replace(" 年春节日期", " 年春节")
                              for value in warnings],
    }
