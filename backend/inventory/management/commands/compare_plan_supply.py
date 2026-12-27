"""补货建议改扣“未到数量”前后各算一遍，出变化表。只读，不写库。

同一份库存、同一份销售，每个货品按切换前的扣法和“扣未到数量”各算一次。
总览已经切换成扣未到数量，所以“改后”那一列必须和线上总览一致，有一条对不上就报错退出。
切换前给人看的变化表要用切换前的版本跑。
到货一个都没算出来过时不出表；有没重算、算失败的货品时照出，在汇总开头和表头写明。
"""
from __future__ import annotations

from collections import defaultdict
import csv
import math
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from ai_assistant.schedule_monitor import ALERT_LABELS, _is_replenished
from inventory import arrival_rules as rules, arrivals, guangdong, plan_supply, query
from inventory.arrivals import is_tracked, shanghai_today
from inventory.models import InventoryArrivalState, ReplenishmentPlanItem
from inventory.plans import confirmed_plan_quantities
from sales.auth import Principal


COLUMNS = (
    "货品", "货品名称", "仓", "采购", "日均", "可用", "现在扣", "改后扣", "现在建议", "改后建议", "变化",
    "超期未到件数", "变化原因", "是否推算", "监控跟进是否会变",
)
TRUST_COLUMN = "到货数可不可信"


class Command(BaseCommand):
    help = "对比补货建议改扣未到数量前后的变化（只读）；改后列和线上总览核对"

    def add_arguments(self, parser):
        parser.add_argument("--out", required=True, help="CSV 写到哪个目录")

    def handle(self, *args, **options):
        target = Path(options["out"]).expanduser()
        if not target.is_dir():
            raise CommandError(f"目录不存在：{target}")
        # 整段读同一份数据，并且从数据库层面禁止写入。
        outermost = not connection.in_atomic_block
        with transaction.atomic():
            if outermost and connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            columns, rows, summary = compare()
        stamp = timezone.now().astimezone(rules.SHANGHAI).strftime("%Y%m%d-%H%M%S")
        table = target / f"补货建议对比-{stamp}.csv"
        with table.open("x", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
        note = target / f"补货建议对比-{stamp}-汇总.txt"
        note.write_text("\n".join(summary) + "\n", encoding="utf-8")
        for line in summary:
            self.stdout.write(line)
        self.stdout.write(f"明细：{table}")


def _suggested(item: dict, planned: int, target_days: int, gd) -> int | None:
    """和总览同一公式，只换扣减数。"""
    daily = item["averageDailySales"]
    if daily is None or daily <= 0:
        return None
    value = max(0, math.ceil(
        daily * target_days - item["availableQuantity"] - item["sourceInTransitQuantity"] - planned))
    hold, _note = query._suggestion_hold(value, item["sales30d"], item["effectiveSalesDays"], gd)
    return None if hold else value


def _untrusted_arrivals() -> dict[str, str]:
    """广东仓有已确认计划、但到货没按现在的库存和计划算出来的货品。一个都没算出来过就报错。"""
    codes = sorted({plan.product_code for plan in arrivals.plan_queryset("confirmed")})
    if not codes:
        return {}
    status = dict(InventoryArrivalState.objects.filter(
        warehouse=arrivals.WAREHOUSE, product_code__in=codes).values_list("product_code", "status"))
    if all(status.get(code, "failed") == "failed" for code in codes):
        raise CommandError(
            "到货一个都还没算出来过，变化表不能用。请先在备货计划页点“开始计算”（点过的看失败原因后重算），再跑一次。")
    return {
        code: "没算过" if code not in status else "算失败" if status[code] == "failed" else "没重算"
        for code in arrivals._needs_calculation(codes)
    }


def compare() -> tuple[list[str], list[dict[str, object]], list[str]]:
    principal = Principal("compare-plan-supply@local", "对比命令", "admin", None)
    latest, items, settings, _start, _end, _revision = query._uncached_overview_items(principal, {})
    if latest is None:
        raise CommandError("还没有库存快照，无法对比")
    included = [item for item in items if item["includedInInventory"]]
    stale = (timezone.localdate() - latest.snapshot_date).days > 3
    suppressed = query._quality(included, stale, bool(settings["autoReplenishment"]))["recommendationsSuppressed"]
    today = shanghai_today()
    untrusted = _untrusted_arrivals()
    trust_column = TRUST_COLUMN + (f"（{len(untrusted)} 个货品不可信）" if untrusted else "")

    open_plans = list(ReplenishmentPlanItem.objects.filter(
        Q(status__in=["draft", "confirmed"]) | Q(status="completed", source_batch_id=latest.id)))
    other: dict[tuple[str, str], int] = defaultdict(int)      # 草稿和本批次已完成：两种扣法一样
    confirmed: dict[tuple[str, str], int] = defaultdict(int)  # 已确认的订货数：现在全扣
    buyers: dict[tuple[str, str], set[str]] = defaultdict(set)
    for plan in open_plans:
        key = (plan.warehouse, plan.product_code)
        (confirmed if plan.status == "confirmed" else other)[key] += int(plan.planned_quantity)
        if plan.buyer.strip():
            buyers[key].add(plan.buyer.strip())
    supply: dict[tuple[str, str], list[plan_supply.PlanSupply]] = defaultdict(list)
    for part in plan_supply.confirmed_supply([p for p in open_plans if p.status == "confirmed"], today):
        supply[(part.warehouse, part.product_code)].append(part)
    counted = {plan.id for plan in open_plans}
    for part in plan_supply.closed_supply():  # 本批次已完成的已按订货数扣过
        if part.plan_id not in counted:
            supply[(part.warehouse, part.product_code)].append(part)

    codes = sorted({item["productCode"] for item in items if item["warehouse"] == "广东仓"})
    risks = guangdong.overview_risks(principal, codes)
    follow = _monitor_changes(principal)

    rows: list[dict[str, object]] = []
    increased, increased_units, decreased = 0, 0, 0
    for item in sorted(items, key=lambda value: (value["productCode"], value["warehouse"])):
        key = (item["warehouse"], item["productCode"])
        parts = supply.get(key, [])
        planned_now = other.get(key, 0) + confirmed.get(key, 0)
        planned_new = other.get(key, 0) + sum(part.deducted for part in parts)
        gd = risks.get(item["productCode"]) if item["warehouse"] == "广东仓" else None
        now = _suggested(item, planned_now, int(settings["targetDays"]), gd)
        new = _suggested(item, planned_new, int(settings["targetDays"]), gd)
        if planned_new != item["plannedInTransitQuantity"] or new != item["suggestedQuantity"]:
            raise CommandError(
                f"“改后”列和线上不一致：{item['warehouse']} {item['productCode']}，"
                f"扣减 {planned_new}/{item['plannedInTransitQuantity']}，建议 {new}/{item['suggestedQuantity']}")
        if suppressed:
            now = new = None
        change = (new or 0) - (now or 0)
        if change > 0:
            increased, increased_units = increased + 1, increased_units + change
        elif change < 0:
            decreased += 1
        overdue = sum(part.overdue for part in parts)
        monitor_change = ""
        if item["warehouse"] == "广东仓":
            if item["productCode"] in follow["released"]:
                monitor_change = "会"
            elif item["productCode"] in follow["arrived"]:
                monitor_change = "货到齐也放出才会"
        doubt = untrusted.get(item["productCode"], "") if item["warehouse"] == "广东仓" else ""
        if not (planned_now or planned_new or overdue or change or monitor_change or doubt):
            continue
        reasons = []
        if overdue:
            reasons.append("超期未到")
        if any(part.received and not (part.deducted or part.overdue) for part in parts):
            reasons.append("货已到")
        if any(part.received and (part.deducted - part.pending or part.overdue) for part in parts):
            reasons.append("部分到")
        if any(part.pending for part in parts):
            reasons.append("到货还没进库存")
        rows.append({
            "货品": item["productCode"], "货品名称": item["productName"], "仓": item["warehouse"],
            "采购": "、".join(sorted(buyers.get(key, ()))),
            "日均": "" if item["averageDailySales"] is None else round(item["averageDailySales"], 2),
            "可用": item["availableQuantity"], "现在扣": planned_now, "改后扣": planned_new,
            "现在建议": "" if now is None else now, "改后建议": "" if new is None else new,
            "变化": change or "", "超期未到件数": overdue or "", "变化原因": "、".join(reasons),
            "是否推算": "推算" if any(part.estimated for part in parts) else "",
            "监控跟进是否会变": monitor_change,
            trust_column: f"不可信：{doubt}" if doubt else "",
        })

    summary = [
        f"库存快照 {latest.snapshot_date.isoformat()}，比门槛日用的日期 {today.isoformat()}。",
        f"建议量增加 {increased} 个货品仓，共 {increased_units} 件；减少 {decreased} 个。",
    ]
    if suppressed:
        summary.append("现在总览没有给出补货建议（数据质量门禁或系统设置），两列建议量都是空的。")
    summary.extend(_selfop_changes(today))
    reported = follow["reported"]
    summary.append(
        f"广东仓监控不再按“跟进”处理的货品 {len(follow['released'])} 个，其中每天 9 点的消息会多报 {len(reported)} 个"
        + (f"：{'、'.join(reported)}" if reported else "") + "。")
    total = follow["total"]
    summary.append(f"改后每天 9 点的消息一共会报 {total} 个（现在 {follow['current']} 个）。")
    if follow["arrived"]:
        extra = follow["arrivedReported"]
        summary.append(
            f"另有 {len(follow['arrived'])} 个货已到齐、没点“完成”的货品仍按“跟进”处理；如果也放出，会再多报 {len(extra)} 个"
            + (f"：{'、'.join(extra)}" if extra else "") + f"，一共 {total + len(extra)} 个。")
    if untrusted:
        summary[:0] = [
            f"【注意】有 {len(untrusted)} 个货品的到货没有按现在的库存和计划算出来，它们的“改后”数和下面的合计都不可信。"
            "请先在备货计划页重算，再跑一次。",
            "不可信的货品：" + "、".join(f"{code}（{why}）" for code, why in sorted(untrusted.items())) + "。",
        ]
    return [*COLUMNS, trust_column], rows, summary


def _monitor_changes(principal) -> dict[str, object]:
    """哪些货品会从“跟进”里放出来，其中哪些因此进 9 点的消息。"""
    data = guangdong.monitor(principal, {"version": guangdong.version()}, export=True)
    plans = guangdong._latest_plans([row["productCode"] for row in data["items"]])
    arrived_ids = plan_supply.arrived_follow_ids(list(plans.values()))
    released, reported, arrived, arrived_reported = [], [], [], []
    total = 0
    for row in data["items"]:
        alerted = row["risk"] in ALERT_LABELS and not _is_replenished(row)
        total += alerted
        plan = plans.get(row["productCode"])
        if plan is None:
            continue
        if row["replenishmentReleased"]:
            # 监控已经切换：按切换前的规则判断它原来是不是“跟进”。
            remaining = row.get("replenishmentRemainingQuantity") or 0
            if not (plan.guangdong_health.get("active") is True
                    or (plan.status == "confirmed" and not row["riskOverride"] and remaining > 0)):
                continue
            released.append(row["productCode"])
            if row["risk"] in ALERT_LABELS:
                reported.append(row["productCode"])
        elif plan.id in arrived_ids and row.get("replenished"):
            arrived.append(row["productCode"])
            risk = (row["riskOverride"] or row["autoRisk"]) if row.get("riskSource") == "备货跟进" else row["risk"]
            if risk in ALERT_LABELS and not alerted:
                arrived_reported.append(row["productCode"])
    return {"released": sorted(released), "reported": sorted(reported), "arrived": sorted(arrived),
            "arrivedReported": sorted(arrived_reported), "current": total - len(reported), "total": total}


def _selfop_changes(today) -> list[str]:
    """自营补货汇总只看认不出到货的仓；那里新旧扣法应当一样。"""
    codes = sorted(set(ReplenishmentPlanItem.objects.filter(status="confirmed").values_list("product_code", flat=True)))
    before, _overdue = confirmed_plan_quantities(codes, today)
    after, _overdue = plan_supply.plan_supply(codes, today)
    changed = sorted(
        key for key in set(before) | set(after)
        if not is_tracked(key[0]) and before.get(key, 0) != after.get(key, 0))
    if not changed:
        return ["自营补货汇总的扣减没有变化。"]
    return [f"自营补货汇总有 {len(changed)} 个货品仓的扣减会变："
            + "；".join(f"{warehouse} {code} {before.get((warehouse, code), 0)}→{after.get((warehouse, code), 0)}"
                        for warehouse, code in changed)]
