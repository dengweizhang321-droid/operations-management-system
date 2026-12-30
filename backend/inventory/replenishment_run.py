"""备货提交审批的按步执行：写备货表、附图、写标记、发起（或等人点）、标其他行、发群。

每一步做完就落库，进程重启后从没做完的地方接着走。两件收不回的事单独保护：
- 流程：调用之前先记“发起中”，记上了才调用；之后只读链接，任何报错都不再调用第二次。
- 群消息：整次备货一个防重号，发出或不确定后不再自动发。
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import hashlib
import json
import logging
import time
import uuid
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from . import replenishment_image as image
from .dingtalk_group_message import (
    APPROVED_GROUP_NAME, APPROVED_ROBOT_NAME, DingTalkGroupGateway, _deliver_preview, build_group_preview,
)
from .dingtalk_sync import DingTalkReplenishmentGateway, _plan_digest, load_target, sync_replenishment_plan
from .errors import InventoryApiError
from .models import (
    ReplenishmentApproval,
    ReplenishmentApprovalItem,
    ReplenishmentGroupDelivery,
    ReplenishmentPlanItem,
    ReplenishmentSubmission,
)
from .plan_evidence import record_event
from .plans import import_plans, plan_payload
from .replenishment_submit import (
    MAX_ROWS, DingTalkDirectory, check_rows, format_suppliers, group_rows, names, unique_suppliers,
)
from .replenishment_table import ApprovalConfig, ApprovalTable, FlowRejected, RowChanged, switches
from .revisions import bump_revision
from .write_requests import lock_active_authority


SHANGHAI = ZoneInfo("Asia/Shanghai")
LEASE = timedelta(minutes=10)  # 比最慢的一步长得多
LINK_WAIT = timedelta(minutes=2)  # 发起后等审批链接
CLICK_WAIT = timedelta(minutes=30)  # 等人点按钮
GROUP_MISSING_WAIT = timedelta(minutes=1)  # 刚提示群消息不确定，先等一分钟再允许说“群里没有”
NOT_LAUNCHED = ("preparing", "waiting_click", "failed")
REPEAT_WINDOW = timedelta(days=7)  # 这么久以内又下同一个货品，要明说“再备一次”
MORE, WAIT, DONE = "more", "wait", "done"
LAUNCHING_MARK = "系统发起中，不要点"
HOLD_MARK = "先不要点，数据有变化"
GROUP_UNKNOWN = ("审批已发起，群消息不确定有没有发出，没有重发。"
                 "请先看群里有没有：有就回“群里有了”，没有就回“群里没有”")
logger = logging.getLogger(__name__)


def _wait_mark(count: int) -> str:
    return f"待发起：点这一行（共 {count} 个货品）" if count > 1 else "待发起：点这一行"


def _follower_mark(main_no: str) -> str:
    return f"随 {main_no} 一起提交，不用点"


def _followed_mark(main_no: str) -> str:
    return f"已随 {main_no} 一起提交"


def maybe_clicked(approval) -> bool:
    """叫过本人点按钮、链接还没看到：很可能已经点了，不能说没发起，也不能叫人再点。"""
    return approval.status in {"preparing", "waiting_click"} and bool(approval.progress.get("askedClick"))


def awaiting_answer(approval) -> bool:
    """停下来等本人回“已经发起了”还是“没有发起”的那张（本人点的）。"""
    return approval.status == "uncertain" and bool(approval.progress.get("askedClick"))


def question(numbers: str) -> str:
    return (f"{numbers} 没看到审批链接，请到钉钉“我发起的”里看有没有这张单，再回复“已经发起了”或“没有发起”。"
            "回复前不要点按钮。"
            "如果其实已经点过，回“没有发起”会多出一张审批，请先到钉钉“我发起的”确认")


def _asking(reason: str, numbers: str) -> str:
    return f"{reason.rstrip('。')[:250]}。{question(numbers)}"[:500]


class _SentElsewhere(Exception):
    """要发的计划刚被别处发过群。"""


class _LeaseLost(Exception):
    """这次执行的占位已经被别的执行接手或释放，不能再写库。"""


class DataChanged(InventoryApiError):
    """图或数对不上了：停下的同时把主行改成“先不要点”。"""

    def __init__(self, message: str, approval, *, restore: str = "") -> None:
        super().__init__(message, code="conflict", status=409)
        self.approval = approval
        self.restore = restore  # 备货表里手工改过时：要改回什么


def _write():
    """库存写入照旧先确认写入权威。"""
    block = transaction.atomic()

    class Locked:
        def __enter__(self):
            block.__enter__()
            try:
                lock_active_authority()
            except BaseException as error:
                block.__exit__(type(error), error, error.__traceback__)
                raise

        def __exit__(self, *details):
            return block.__exit__(*details)

    return Locked()


def _save(row, **values) -> None:
    with _write():
        for name, value in values.items():
            setattr(row, name, value)
        row.save(update_fields=[*values, "updated_at"])


def content_digest(rows: list[dict]) -> str:
    """认“同样的内容又下了一次指令”。"""
    keys = ("productCode", "warehouse", "plannedQuantity", "supplier", "buyer", "operatorName",
            "department", "planType", "orderDate", "requiresInspection")
    # 日期可能是 date，也可能已经是字符串，两种写法摘要要一样。
    canonical = sorted(json.dumps([row.get(key) for key in keys], ensure_ascii=False, default=str) for row in rows)
    return hashlib.sha256("\n".join(canonical).encode("utf-8")).hexdigest()


def _system_operators(groups, system_launch, confirmer_user_id, bound_user_id=None, resolve=None) -> set[str]:
    """哪些“对应运营”的那张由系统发起：开关开着、运营是绑定账号本人、确认的也是这个人。"""
    if not system_launch or not confirmer_user_id:
        return set()
    bound_user_id = bound_user_id or load_target().profile.split(":", 1)[1]
    if confirmer_user_id != bound_user_id:
        return set()
    resolve = resolve or DingTalkDirectory().user
    return {
        group.operator for group in groups
        if len(names(group.operator)) == 1 and resolve(group.operator) == bound_user_id
    }


def approval_table() -> ApprovalTable:
    return ApprovalTable(DingTalkReplenishmentGateway())


def _require_enabled() -> None:
    if not switches()["enabled"]:
        raise InventoryApiError("备货自动提交审批还没有开启", code="conflict", status=409)


def _preload_history(rows: list[dict], source_key: str) -> dict[str, object]:
    """批量预加载同仓库同货品的在途/历史计划与审批记录，避免大批量 examine 产生 N+1 SQL。"""
    if not rows:
        return {"earlier": [], "confirmed_by_key": {}, "submitted_plan_ids": set()}
    since = timezone.now() - REPEAT_WINDOW
    warehouses = {str(row.get("warehouse") or "") for row in rows}
    codes = {str(row.get("productCode") or "") for row in rows}
    row_ids = {str(row.get("id") or "") for row in rows}

    all_plans = list(
        ReplenishmentPlanItem.objects.filter(
            warehouse__in=warehouses, product_code__in=codes,
        ).exclude(status="cancelled")
    )
    plans_by_id = {plan.id: plan for plan in all_plans}
    confirmed_by_key: dict[tuple[str, str], list[ReplenishmentPlanItem]] = {}
    for plan in all_plans:
        if plan.status == "confirmed" and plan.id not in row_ids:
            confirmed_by_key.setdefault((plan.warehouse, plan.product_code), []).append(plan)

    if not plans_by_id:
        return {"earlier": [], "confirmed_by_key": confirmed_by_key, "submitted_plan_ids": set()}

    all_items = list(
        ReplenishmentApprovalItem.objects.filter(plan_id__in=plans_by_id, active=True).order_by("-id")
    )
    submitted_plan_ids = {item.plan_id for item in all_items}
    if not all_items:
        return {
            "earlier": [],
            "confirmed_by_key": confirmed_by_key,
            "submitted_plan_ids": submitted_plan_ids,
        }

    approval_ids = {item.approval_id for item in all_items}
    approvals_by_id = {
        approval.id: approval
        for approval in ReplenishmentApproval.objects.filter(id__in=approval_ids).exclude(status="voided")
    }
    submission_ids = {approval.submission_id for approval in approvals_by_id.values()}
    submissions_by_id = (
        {
            submission.id: submission
            for submission in ReplenishmentSubmission.objects.filter(id__in=submission_ids).exclude(status="cancelled")
        }
        if submission_ids else {}
    )

    items_by_key: dict[tuple[str, str], list[ReplenishmentApprovalItem]] = {}
    for item in all_items:
        plan = plans_by_id[item.plan_id]
        items_by_key.setdefault((plan.warehouse, plan.product_code), []).append(item)

    matched: list[tuple[str, str, ReplenishmentPlanItem, ReplenishmentApproval, ReplenishmentSubmission]] = []
    matched_approval_ids: set[int] = set()
    for row in rows:
        warehouse, code = str(row.get("warehouse") or ""), str(row.get("productCode") or "")
        for item in items_by_key.get((warehouse, code), ()):
            approval = approvals_by_id.get(item.approval_id)
            submission = submissions_by_id.get(approval.submission_id) if approval else None
            if not submission or (source_key and submission.source_key == source_key):
                continue
            if submission.status == "completed" and submission.created_at < since:
                continue
            matched.append((code, warehouse, plans_by_id[item.plan_id], approval, submission))
            matched_approval_ids.add(approval.id)
            break

    items_by_approval: dict[int, list[ReplenishmentApprovalItem]] = {}
    if matched_approval_ids:
        for item in ReplenishmentApprovalItem.objects.filter(
            approval_id__in=matched_approval_ids, active=True,
        ).order_by("approval_id", "position", "id"):
            items_by_approval.setdefault(item.approval_id, []).append(item)

    earlier = [
        (code, warehouse, plan, approval, submission, items_by_approval.get(approval.id, []))
        for code, warehouse, plan, approval, submission in matched
    ]
    return {
        "earlier": earlier,
        "confirmed_by_key": confirmed_by_key,
        "submitted_plan_ids": submitted_plan_ids,
    }


def reminders(rows: list[dict], source_key: str = "", *, _history: dict[str, object] | None = None) -> list[str]:
    """超过 7 天还没完成的计划只在摘要里提一行，不拦。"""
    since = timezone.now() - REPEAT_WINDOW
    history = _history if _history is not None else _preload_history(rows, source_key)
    listed = {plan.id for _code, _warehouse, plan, *_ in history["earlier"]}
    confirmed_by_key: dict[tuple[str, str], list[ReplenishmentPlanItem]] = history["confirmed_by_key"]
    found = []
    for row in rows:
        key = (str(row.get("warehouse") or ""), str(row.get("productCode") or ""))
        older = [
            plan for plan in confirmed_by_key.get(key, ())
            if plan.created_at < since and plan.id not in listed
        ]
        if quantity := sum(plan.planned_quantity for plan in older):
            found.append(f"{row.get('productCode')}（{row.get('warehouse')}）：另有未完成的计划 {quantity} 件")
    return found


def _how_to_go_on(submission) -> str:
    if submission.status == "waiting_click":
        return "在等你在备货表点“备货流程发起”，点完会自动接着做"
    if submission.status == "running":
        return "正在做，做完会告诉你"
    reason = submission.error or "停下了"
    return f"停在：{reason}" + ("" if "回复" in reason else "。回复“继续”接着做")


def _repeats(
    rows: list[dict], source_key: str, rejected, read: Callable[[list[str]], dict] | None = None,
    *, _history: dict[str, object] | None = None,
) -> list[tuple[str, bool]]:
    """每一条重复要怎么说；第二个值为真表示那张审批已经驳回或撤销，出路是重新提交。"""
    history = _history if _history is not None else _preload_history(rows, source_key)
    earlier = history["earlier"]
    live: dict = {}
    records = list(dict.fromkeys(
        items[0].record_id for *_, approval, _submission, items in earlier
        if approval.status == "launched" and items and items[0].record_id
    ))
    if read and records:  # 半小时读一次，下指令这会儿可能还没记下
        try:
            live = read(records)
        except InventoryApiError:
            logger.warning("replenishment_repeat_status_unread", exc_info=True)
    found = []
    for code, warehouse, plan, approval, submission, items in earlier:
        when = submission.created_at.astimezone(SHANGHAI).strftime("%m-%d")
        number, quantity = main_no(approval), plan.planned_quantity
        status = live.get(items[0].record_id if items else "", (approval.approval_status, ""))[0]
        head = f"{code}（{warehouse}）：{when} "
        if approval.status == "launched" and status in rejected:
            word = "已撤销" if status == "已撤销" else "被驳回"
            found.append((
                f"{head}随 {number} 提交的 {quantity} 件，审批{word}。"
                f"要重报请回复“重新提交 {number}”，不要了请回复“取消 {number} 的计划”", True))
        elif submission.status == "completed":
            found.append((f"{head}已随 {number} 提交 {quantity} 件", False))
        else:
            sent = f"已随 {number} 提交 {quantity} 件" if number else f"已经提交了 {quantity} 件"
            found.append((f"{head}{sent}，还没走完。{_how_to_go_on(submission)}", False))
    # 没经过这里提交的计划（网页或钉钉老办法建的）一样算备过了。
    since = timezone.now() - REPEAT_WINDOW
    submitted = history["submitted_plan_ids"]
    confirmed_by_key: dict[tuple[str, str], list[ReplenishmentPlanItem]] = history["confirmed_by_key"]
    for row in rows:
        key = (str(row.get("warehouse") or ""), str(row.get("productCode") or ""))
        plans = [
            plan for plan in confirmed_by_key.get(key, ())
            if plan.created_at >= since and plan.id not in submitted
        ]
        if plans:
            when = max(plan.created_at for plan in plans).astimezone(SHANGHAI).strftime("%m-%d")
            quantity = sum(plan.planned_quantity for plan in plans)
            found.append((
                f"{row.get('productCode')}（{row.get('warehouse')}）：{when} 已有确认的计划 {quantity} 件", False))
    return found


def repeated(rows: list[dict], source_key: str = "") -> list[str]:
    return [text for text, _rejected in _repeats(rows, source_key, ApprovalConfig.rejected)]


def examine(
    payloads: list[dict], *, confirmer_user_id: str = "", source_key: str = "", allow_repeat: bool = False,
) -> dict[str, object]:
    """提交前把会发生什么、为什么不能提交一次说清。只读：不建计划，不写钉钉。"""
    _require_enabled()
    table = approval_table()
    table.verify_schema()
    directory = DingTalkDirectory(table.gateway)
    resolved_operator = ""
    if confirmer_user_id and any(not str(payload.get("operatorName") or "").strip() for payload in payloads):
        resolved_operator = directory.user_name(confirmer_user_id)
    rows: list[dict] = []
    auto_filled: list[dict[str, object]] = []
    for index, payload in enumerate(payloads):
        row = {**payload, "id": str(index)}
        row_auto = list(row.pop("_autoFilled", ()) or ())
        if not str(row.get("operatorName") or "").strip() and resolved_operator:
            row["operatorName"] = resolved_operator
            if "operatorName" not in row_auto:
                row_auto.append("operatorName")
        if row_auto:
            auto_filled.append({
                "productCode": row["productCode"],
                "warehouse": row["warehouse"],
                "fields": row_auto,
                "values": {field: row.get(field) for field in row_auto},
            })
        rows.append(row)
    problems = check_rows(rows, directory)
    digest = content_digest(rows)
    history = None if problems else _preload_history(rows, source_key)
    found = [] if problems else _repeats(
        rows, source_key, table.config.rejected, table.approval_states, _history=history,
    )
    repeats = [text for text, _rejected in found]
    if repeats and not allow_repeat:
        # 驳回或撤销的另有出路（重新提交），不引人去“再备一次”。
        hint = [] if all(rejected for _text, rejected in found) else [
            "确实要再备一次，请回复：再备一次（只是改备注的话，不用再备）"]
        problems = [*repeats, *hint]
    groups = group_rows(rows) if rows else []
    system_operators = (
        set() if problems else _system_operators(
            groups, switches()["systemLaunch"], confirmer_user_id, resolve=directory.user))
    return {
        "ok": not problems,
        "problems": problems,
        "repeats": repeats,
        "reminders": [] if problems else reminders(rows, source_key, _history=history),
        "autoFilled": auto_filled,
        "contentSha256": digest,
        "totalQuantity": sum(int(row["plannedQuantity"]) for row in rows),
        "rows": [
            {key: row.get(key) for key in (
                "productCode", "productName", "brand", "supplier", "warehouse", "buyer", "operatorName",
                "plannedQuantity", "sales30dQuantity", "department", "planType", "orderDate",
                "requiresInspection", "notes")}
            for row in rows
        ],
        "approvals": [
            {
                "buyer": group.buyer, "operator": group.operator, "warehouse": group.warehouse,
                "supplier": group.supplier, "suppliers": list(group.suppliers),
                "department": group.department,
                "requiresInspection": group.requires_inspection, "count": len(group.rows),
                "quantity": sum(int(row["plannedQuantity"]) for row in group.rows),
                "mode": "system" if group.operator in system_operators else "click",
                "mainProductCode": group.rows[0]["productCode"],
                "productCodes": [row["productCode"] for row in group.rows],
            }
            for group in groups
        ],
        "group": {
            "name": APPROVED_GROUP_NAME, "robot": APPROVED_ROBOT_NAME,
            "mentions": list(dict.fromkeys(name for row in rows for name in names(row.get("buyer")))),
        },
    }


def submit(
    payloads: list[dict], *, source_key: str, actor_email: str, content_sha256: str, source_batch_id: str,
    confirmer_name: str = "", confirmer_user_id: str = "", allow_repeat: bool = False,
) -> dict[str, object]:
    """确认之后：建计划并登记这次备货，一起成功或一起不建。同一个来源只建一次。"""
    _require_enabled()
    existing = _existing(source_key)
    if existing is not None:
        return _submitted(existing)
    facts = examine(
        payloads, confirmer_user_id=confirmer_user_id, source_key=source_key, allow_repeat=allow_repeat)
    if facts["contentSha256"] != content_sha256:
        raise InventoryApiError("内容变了，没有建计划，请重新下指令", code="conflict", status=409)
    if facts["problems"]:
        raise InventoryApiError("不能提交：" + "；".join(facts["problems"]), code="conflict", status=409)
    fact_rows = facts.get("rows")
    if isinstance(fact_rows, list) and len(fact_rows) == len(payloads):
        resolved_payloads = [
            {
                **{key: value for key, value in payload.items() if key != "_autoFilled"},
                "operatorName": fact_row.get("operatorName") or payload.get("operatorName") or "",
            }
            for payload, fact_row in zip(payloads, fact_rows)
        ]
    else:
        resolved_payloads = [
            {key: value for key, value in payload.items() if key != "_autoFilled"}
            for payload in payloads
        ]
    operators = {item["operator"] for item in facts["approvals"] if item["mode"] == "system"}
    try:
        with _write():
            existing = _existing(source_key)
            if existing is None:
                plans = import_plans(resolved_payloads, actor_email, content_sha256, source_batch_id, max_rows=MAX_ROWS)
                # 导入计划时会锁库存范围头：同一时刻的另一次走到这里时，先到的那次已经提交了。
                if _existing(source_key) is not None:
                    raise _AlreadyRegistered()
                bound = load_target().profile.split(":", 1)[1] if operators else ""
                existing = create_submission(
                    source_key, actor_email, [plan.id for plan in plans], confirmer_name=confirmer_name,
                    confirmer_user_id=confirmer_user_id, system_launch=bool(operators), bound_user_id=bound or None,
                    allow_repeat=allow_repeat,
                    # 钉钉上查过的结果直接用，事务里不再发请求。
                    operator_user_id=lambda name: bound if name in operators else "")
    except _AlreadyRegistered:  # 这一次建的计划整个退回
        existing = _existing(source_key)
    return _submitted(existing)


class _AlreadyRegistered(Exception):
    pass


def _existing(source_key: str) -> ReplenishmentSubmission | None:
    return ReplenishmentSubmission.objects.filter(source_key=source_key).first()


def _submitted(submission) -> dict[str, object]:
    approvals = approvals_of(submission.id)
    items = [items_of(approval) for approval in approvals]
    plan_ids = [item.plan_id for group in items for item in group]
    return {
        "ok": True, "submissionId": submission.id, "planIds": plan_ids, "importedCount": len(plan_ids),
        "approvals": [{"sequence": approval.sequence, "mode": approval.mode, "count": len(group)}
                      for approval, group in zip(approvals, items)],
    }


def create_submission(
    source_key: str,
    actor_email: str,
    plan_ids: list[str],
    *,
    confirmer_name: str = "",
    confirmer_user_id: str = "",
    system_launch: bool | None = None,
    bound_user_id: str | None = None,
    operator_user_id: Callable[[str], str] | None = None,
    allow_repeat: bool = False,
    resubmitting: bool = False,
) -> ReplenishmentSubmission:
    """登记一次备货。同一个来源只建一次；只收传进来的这些计划。

    系统代为发起要三样都满足：开关打开、对应运营就是绑定账号本人、确认的也是这个人。
    """
    existing = ReplenishmentSubmission.objects.filter(source_key=source_key).first()
    if existing is not None:
        return existing
    if not 1 <= len(plan_ids) <= MAX_ROWS or len(set(plan_ids)) != len(plan_ids):
        raise InventoryApiError(f"一次提交 1 到 {MAX_ROWS} 条备货计划")
    found = {plan.id: plan for plan in ReplenishmentPlanItem.objects.filter(id__in=plan_ids)}
    if len(found) != len(plan_ids):
        raise InventoryApiError("部分备货计划不存在", code="not_found", status=404)
    plans = [found[plan_id] for plan_id in plan_ids]
    if any(plan.status != "confirmed" for plan in plans):
        raise InventoryApiError("只能提交已确认的备货计划", code="conflict", status=409)
    # 以前就写进过备货表的计划可能已经用别的办法报过审批，一律不收；驳回后重新提交除外。
    written = [plan.product_code for plan in plans
               if plan.dingtalk_record_id or plan.dingtalk_sync_status != "not_synced"]
    if written and not resubmitting:
        raise InventoryApiError(
            f"{'、'.join(written)} 以前写进过备货表，不能提交审批", code="conflict", status=409)
    rows = [plan_payload(plan) for plan in plans]
    groups = group_rows(rows)

    system_launch = switches()["systemLaunch"] if system_launch is None else system_launch
    system_operators = _system_operators(
        groups, system_launch, confirmer_user_id, bound_user_id, operator_user_id)

    try:
        with _write():
            if ReplenishmentApprovalItem.objects.filter(plan_id__in=plan_ids, active=True).exists():
                raise InventoryApiError("有计划已经随别的审批提交，没有重复提交", code="conflict", status=409)
            if not allow_repeat and not resubmitting and (repeats := repeated(rows)):
                raise InventoryApiError("；".join(repeats), code="conflict", status=409)
            submission = ReplenishmentSubmission.objects.create(
                id=str(uuid.uuid4()), source_key=source_key, content_sha256=content_digest(rows),
                confirmed_by=actor_email[:320], confirmer_name=confirmer_name[:200], status="running")
            for sequence, group in enumerate(groups, start=1):
                approval = ReplenishmentApproval.objects.create(
                    submission_id=submission.id, sequence=sequence, main_plan_id=group.rows[0]["id"],
                    mode="system" if group.operator in system_operators else "click", status="preparing")
                ReplenishmentApprovalItem.objects.bulk_create([
                    ReplenishmentApprovalItem(approval_id=approval.id, plan_id=row["id"], position=position)
                    for position, row in enumerate(group.rows, start=1)
                ])
            for plan in plans:
                record_event(plan.id, "submitted", actor_email)
            bump_revision({"kind": "replenishment_submitted", "submissionId": submission.id})
            return submission
    except IntegrityError as error:
        existing = ReplenishmentSubmission.objects.filter(source_key=source_key).first()
        if existing is not None:
            return existing
        raise InventoryApiError("有计划已经随别的审批提交，没有重复提交", code="conflict", status=409) from error


def approvals_of(submission_id: str) -> list[ReplenishmentApproval]:
    return list(ReplenishmentApproval.objects.filter(submission_id=submission_id)
                .exclude(status="voided").order_by("sequence", "id"))


def items_of(approval: ReplenishmentApproval) -> list[ReplenishmentApprovalItem]:
    return list(ReplenishmentApprovalItem.objects.filter(approval_id=approval.id, active=True).order_by("position", "id"))


def _plans_of(items: list[ReplenishmentApprovalItem]) -> list[ReplenishmentPlanItem]:
    found = {plan.id: plan for plan in ReplenishmentPlanItem.objects.filter(id__in=[item.plan_id for item in items])}
    return [found[item.plan_id] for item in items]


def main_no(approval: ReplenishmentApproval) -> str:
    return str((approval.snapshot or {}).get("mainNo") or "")


def _expected_main_quantity(approval):
    if not approval.snapshot:
        return None
    for row in approval.snapshot.get("rows", []):
        if row.get("planId") == approval.main_plan_id:
            return row.get("quantity")
    return None


def _main_product_code(approval) -> str:
    if not approval.snapshot:
        return ""
    for row in approval.snapshot.get("rows", []):
        if row.get("planId") == approval.main_plan_id:
            return str(row.get("productCode") or "")
    return ""


def _seen(approval, state) -> dict:
    """头一次看到审批链接时主行是多少件。审批单取的就是这个数，之后表里再改也不算。"""
    if "seenQuantity" in approval.progress or not hasattr(state, "quantity"):
        return approval.progress
    return {**approval.progress, "seenQuantity": state.quantity}


def _wrong_main_quantity(approval) -> tuple[bool, int | float | None, int | float | None]:
    """返回（主行是否出现过与备货不同的数，看到的数，备货的数）。"""
    expected = _expected_main_quantity(approval)
    if expected is None:
        return False, None, None
    progress = approval.progress or {}
    if "sawOtherQuantity" in progress and progress["sawOtherQuantity"] != expected:
        return True, progress["sawOtherQuantity"], expected
    if "seenQuantity" in progress and progress["seenQuantity"] != expected:
        return True, progress["seenQuantity"], expected
    return False, None, expected


def _not_as_submitted(approval) -> str:
    """发起前或发起时看到过和这次备货不同的主行数量：停住，走撤销后重新提交。"""
    if approval.status != "launched":
        return ""
    wrong, bad, expected = _wrong_main_quantity(approval)
    if not wrong:
        return ""
    number = main_no(approval)
    code = _main_product_code(approval) or number
    where = "表里主行曾经没有备货数量" if bad is None else f"表里曾经是 {bad:g} 件"
    return (f"{number} {where}，审批单可能不是 {expected:g} 件，群消息没发。"
            f"请按顺序做：1. 先在钉钉撤销这张审批；2. 把表里 {code} 的数改回 {expected:g}；"
            f"3. 再回复“重新提交 {number}”。要换数量，请取消后重新下指令")


def _comparable(rows: list[dict], default_supplier: str = "") -> dict[str, dict]:
    result = {}
    for row in rows:
        cleaned = {
            **{key: value for key, value in row.items() if key not in {"approvalStatus", "approvalUrl"}},
            "notes": image.clean_notes(row.get("notes")),
        }
        if "supplier" not in cleaned:
            cleaned["supplier"] = default_supplier
        result[row["planId"]] = cleaned
    return result


def _with_notice(detail: dict, kind: str, text: str) -> dict:
    """要回给确认人的一句话。序号往上加，确认收到后记下序号，同一句不发第二次。"""
    previous = detail.get("notice") or {}
    seq = int(previous.get("seq", 0)) + 1
    if previous and previous["seq"] > detail.get("noticedSeq", 0):  # 上一句还没送到，接在前面
        text = f"{previous['text']}\n\n{text}"
    return {**detail, "notice": {"seq": seq, "kind": kind, "text": text[:2000]}}


def _completed_text(submission, approvals) -> str:
    approvals = [approval for approval in approvals if _alive(approval)]
    numbers = "、".join(main_no(approval) for approval in approvals)
    group = ("群消息已发" if submission.group_status == "sent"
             else "这些计划之前单独发过备货群，这次没有再发群消息")
    unmarked = [code for approval in approvals for code in approval.progress.get("unmarked", [])]
    if len(unmarked) > 15:
        shown = f"{'、'.join(unmarked[:12])} 等 {len(unmarked)} 行"
    else:
        shown = "、".join(unmarked)
    tail = f"。这几行没有标上审批链接：{shown}" if unmarked else ""
    return f"{numbers} 的审批已发起，{group}{tail}"


def pending_notices(now: datetime) -> list[dict[str, object]]:
    found = []
    recent = ReplenishmentSubmission.objects.filter(
        status__in=["waiting_click", "stopped", "uncertain", "completed", "cancelled"], updated_at__gte=now - timedelta(days=7)
    ).order_by("updated_at")
    for submission in recent.iterator(chunk_size=100):
        notice = submission.detail.get("notice")
        only = {"cancelled": "cancelled", "waiting_click": "click"}.get(submission.status)
        if only and (notice or {}).get("kind") != only:
            continue  # 这两种状态下只送当下这一句，之前没送到的旧话不用再说
        if notice and notice["seq"] > submission.detail.get("noticedSeq", 0):
            found.append({
                "submissionId": submission.id, "sourceKey": submission.source_key,
                "confirmedBy": submission.confirmed_by, **notice,
            })
    return found[:20]


def acknowledge(submission_id: str, seq: int) -> None:
    with _write():
        submission = ReplenishmentSubmission.objects.select_for_update().filter(id=submission_id).first()
        if submission is not None and seq > submission.detail.get("noticedSeq", 0):
            submission.detail = {**submission.detail, "noticedSeq": seq}
            submission.save(update_fields=["detail", "updated_at"])


def tick(*, engine: "Engine | None" = None, budget_seconds: float = 25) -> dict[str, object]:
    """定时进程敲一下：在限定时间内把进行中的往前走一段，返回多久后再敲、要通知的话。"""
    if not switches()["enabled"]:
        return {"enabled": False, "retryAfter": 60, "notices": []}
    from . import replenishment_review

    engine = engine or Engine()
    started, retry = time.monotonic(), 60
    for submission_id in ReplenishmentSubmission.objects.filter(
            status="stopped", updated_at__gte=engine.now() - timedelta(days=30)
    ).order_by("-updated_at").values_list("id", flat=True)[:20]:
        engine.retire(submission_id)
    for submission_id in ReplenishmentSubmission.objects.filter(
            status="uncertain", updated_at__gte=engine.now() - timedelta(days=30)
    ).exclude(group_status="uncertain").order_by("-updated_at").values_list("id", flat=True)[:20]:
        try:
            engine.look_for_links(submission_id)
        except Exception:
            logger.exception("replenishment_link_watch_failed")
    active = list(ReplenishmentSubmission.objects.filter(status__in=["running", "waiting_click"])
                  .order_by("updated_at").values_list("id", flat=True)[:20])
    for submission_id in active:
        remaining = budget_seconds - (time.monotonic() - started)
        if remaining <= 0:
            retry = 1
            break
        result = engine.drive(submission_id, seconds=remaining)
        if result == MORE:
            retry = 1
        elif result == WAIT and ReplenishmentApproval.objects.filter(
                submission_id=submission_id, status="launching").exists():
            retry = min(retry, 5)
    try:
        replenishment_review.check(engine)
    except Exception:
        logger.exception("replenishment_review_failed")
    return {"enabled": True, "retryAfter": retry, "notices": pending_notices(engine.now())}


class Engine:
    def __init__(
        self, *, table: ApprovalTable | None = None, group=None, renderer=None,
        now: Callable[[], datetime] = timezone.now,
    ):
        self._table = table
        self._group = group
        self.renderer = renderer
        self.now = now
        self.owner = uuid.uuid4().hex
        self._verified = False
        self._active_submission_id: str | None = None

    def _assert_lease(self) -> None:
        if self._active_submission_id and not ReplenishmentSubmission.objects.filter(
            id=self._active_submission_id, lease_owner=self.owner,
        ).exists():
            raise _LeaseLost()

    def _assert_lease_locked(self) -> None:
        if not self._active_submission_id:
            return
        if not ReplenishmentSubmission.objects.select_for_update().filter(
            id=self._active_submission_id, lease_owner=self.owner,
        ).exists():
            raise _LeaseLost()

    def _save(self, row, **values) -> None:
        with _write():
            self._assert_lease_locked()
            for name, value in values.items():
                setattr(row, name, value)
            row.save(update_fields=[*values, "updated_at"])

    def _remember_quantity(self, approval, state) -> None:
        """叫过本人点按钮以后，只要有一次看到主行数和提交时不同，就持久记下来，表改回去也不清。"""
        if not hasattr(state, "quantity") or not approval.snapshot:
            return
        expected = _expected_main_quantity(approval)
        if expected is None or state.quantity == expected:
            return
        with _write():
            self._assert_lease_locked()
            current = ReplenishmentApproval.objects.select_for_update().filter(id=approval.id).first()
            if current is None or current.status != approval.status:
                return
            if not (maybe_clicked(current) or awaiting_answer(current)):
                return
            if "sawOtherQuantity" in current.progress:
                return
            current.progress = {**current.progress, "sawOtherQuantity": state.quantity}
            current.save(update_fields=["progress", "updated_at"])
            approval.progress = current.progress

    def _schema(self) -> None:
        """读写备货表之前核对这几列的 ID、名称、类型，对不上就停。一个执行器核对一次。"""
        if not self._verified:
            self.table.verify_schema()
            self._verified = True

    @property
    def table(self) -> ApprovalTable:
        if self._table is None:
            self._table = approval_table()
        return self._table

    @property
    def group(self):
        if self._group is None:
            self._group = DingTalkGroupGateway()
        return self._group

    def drive(self, submission_id: str, *, seconds: float | None = None, limit: int = 1000) -> str:
        """连着走，直到要等、停下或做完；给了秒数时超过就先返回，下次接着。"""
        started = timezone.now()
        result = MORE
        for _ in range(limit):
            result = self.step(submission_id)
            if result != MORE or (seconds is not None and (timezone.now() - started).total_seconds() >= seconds):
                break
        return result

    def _claim(self, submission_id: str) -> ReplenishmentSubmission | None:
        now = self.now()
        with _write():
            taken = ReplenishmentSubmission.objects.filter(
                Q(lease_until__isnull=True) | Q(lease_until__lte=now) | Q(lease_owner=self.owner),
                id=submission_id, status__in=["running", "waiting_click"],
            ).update(lease_owner=self.owner, lease_until=now + LEASE)
        return ReplenishmentSubmission.objects.get(id=submission_id) if taken else None

    def step(self, submission_id: str) -> str:
        """做一小步。返回 more（还能接着做）、wait（过一会再看）、done（做完或停下了）。"""
        submission = self._claim(submission_id)
        if submission is None:
            return DONE
        self._active_submission_id = submission_id
        try:
            try:
                result = self._step(submission)
            except _LeaseLost:
                return DONE
            except DataChanged as error:
                try:
                    self._assert_lease()
                    self._hold(error.approval)
                    result = self._stop(submission, str(error))
                except _LeaseLost:
                    return DONE
            except InventoryApiError as error:
                try:
                    result = self._stop(submission, str(error))
                except _LeaseLost:
                    return DONE
            except Exception:
                logger.exception("replenishment_submission_step_failed")
                try:
                    result = self._stop(submission, "执行出错，回复“继续”再试一次")
                except _LeaseLost:
                    return DONE
        finally:
            self._active_submission_id = None
        with _write():
            ReplenishmentSubmission.objects.filter(id=submission_id, lease_owner=self.owner).update(
                lease_owner="", lease_until=None)
        return result

    def _stop(self, submission, message: str, *, status: str = "stopped", ask_others: bool = True) -> str:
        if ask_others and (asked := self._unanswered(
                [item for item in approvals_of(submission.id) if maybe_clicked(item)])):
            for approval in asked:
                number = main_no(approval)
                self._set(approval, status="uncertain", error=_asking(message, number))
            message, status = _asking(message, "、".join(main_no(item) for item in asked)), "uncertain"
        hint = "（前面已完成的步骤不会重做，直接回复“继续”即可从断点接着做）"
        if status == "stopped" and "回复" not in message:
            stored_error = f"{message[:500 - len(hint)]}{hint}"
            message = f"{message}{hint}"
        else:
            stored_error = message[:500]
        self._save(submission, status=status, error=stored_error,
                   detail=_with_notice(submission.detail, status, message))
        return DONE

    def _unanswered(self, approvals, *, allowed: set[str] | None = None) -> list:
        """链接已经回来的当场按已发起记下，返回还没看到链接的。读不到表时一张也不认。"""
        if not approvals:
            return []
        records = {items_of(approval)[0].record_id: approval for approval in approvals}
        try:
            states = self.table.approval_states(list(records))
        except InventoryApiError:
            return approvals
        waiting = []
        for record_id, approval in records.items():
            self._remember_quantity(approval, states[record_id])
            if states[record_id][1]:
                if not self._launched(approval, states[record_id], allowed=allowed):
                    waiting.append(approval)
            else:
                waiting.append(approval)
        return waiting

    def ask_whether_launched(self, submission, reason: str) -> None:
        self._stop(submission, reason)

    def look_for_links(self, submission_id: str) -> None:
        """等本人回话时链接回来了：按已发起处理，接着往下做。"""
        approvals = [item for item in approvals_of(submission_id) if awaiting_answer(item)]
        if not approvals or len(self._unanswered(approvals, allowed={"uncertain"})) == len(approvals):
            return
        if not any(item.status == "uncertain" for item in approvals_of(submission_id)):
            with _write():
                ReplenishmentSubmission.objects.filter(id=submission_id, status="uncertain").update(
                    status="running", error="", updated_at=self.now())

    def retire(self, submission_id: str) -> bool:
        """停着的那次如果计划都取消了，收掉。回复“继续”之前、定时检查时各看一次。"""
        submission = ReplenishmentSubmission.objects.filter(id=submission_id, status="stopped").first()
        if submission is None or submission.group_status in {"sent", "skipped", "uncertain"}:
            return False
        approvals = approvals_of(submission.id)
        if any(_alive(approval) for approval in approvals):
            return False
        try:
            return self._close_cancelled(submission, approvals)
        except InventoryApiError:
            logger.warning("replenishment_retire_failed", exc_info=True)
            return False

    def _drop_cancelled(self, approvals) -> list:
        """还没发起、计划已经一条不剩的审批作废。返回剩下的。已经有人点过的留着按发起处理。"""
        kept = []
        for approval in approvals:
            if approval.status not in NOT_LAUNCHED or _alive(approval):
                kept.append(approval)
                continue
            items = items_of(approval)
            if items and items[0].record_id:
                if self.table.approval_state(items[0].record_id)[1]:
                    kept.append(approval)
                    continue
                self._hold(approval)
                if maybe_clicked(approval):  # 可能已经点了：不作废，问过再说
                    number = main_no(approval)
                    self._set(approval, status="uncertain",
                              error=_asking(f"{number} 里的计划都取消或完成了", number))
                    kept.append(approval)
                    continue
            with _write():
                self._assert_lease_locked()
                if ReplenishmentApproval.objects.filter(id=approval.id, status__in=NOT_LAUNCHED).update(
                        status="voided", updated_at=self.now()):
                    ReplenishmentApprovalItem.objects.filter(approval_id=approval.id).update(active=False)
        return kept

    def _close_cancelled(self, submission, approvals) -> bool:
        """计划全部取消或完成、没什么可提交的：收掉这次备货，免得“继续”又把它捡起来。"""
        kept = self._drop_cancelled(approvals)
        if any(_alive(approval) or approval.status in NOT_LAUNCHED for approval in kept):
            return False
        numbers = "、".join(main_no(approval) for approval in kept)
        tail = (f"{numbers} 的审批发起过，不要了请在钉钉撤销。群消息没发" if numbers
                else "没有发起审批，没有发群消息")
        message = f"这次备货的计划都取消或完成了，这次备货收掉了：{tail}。"
        self._save(submission, status="cancelled", error="", detail=_with_notice(submission.detail, "cancelled", message))
        return True

    def _sync(self, submission, plan_id: str) -> None:
        self._assert_lease()
        try:
            sync_replenishment_plan(plan_id, submission.confirmed_by, gateway=self.table.gateway)
        except InventoryApiError as error:
            plan = ReplenishmentPlanItem.objects.filter(id=plan_id).first()
            if plan and plan.status != "confirmed":
                raise InventoryApiError(
                    f"{plan.product_code} 已经取消或完成，没有写进备货表。回复“重新出图”按剩下的计划重做",
                    code="conflict", status=409) from error
            if plan and "写入后回查不一致" in str(error):
                raise InventoryApiError(
                    f"{plan.product_code} 写表后回查不一致（{error}）。"
                    f"请把表里 {plan.product_code} 的数改回 {plan.planned_quantity}，再回复“继续”；要换数量，请取消后重新下指令",
                    code=error.code, status=error.status) from error
            raise InventoryApiError(
                f"{plan.product_code if plan else plan_id} 没能写进备货表：{error}",
                code=error.code, status=error.status) from error

    def _step(self, submission) -> str:
        approvals = approvals_of(submission.id)
        if (submission.group_status not in {"sent", "skipped", "uncertain"}
                and not all(_alive(approval) for approval in approvals)):
            if not any(_alive(approval) for approval in approvals):
                if self._close_cancelled(submission, approvals):
                    return DONE
            elif len(self._drop_cancelled(approvals)) != len(approvals):
                return MORE
        items = {approval.id: items_of(approval) for approval in approvals}
        # 发起的数和备货的数不一样：当场停，先处理这一张，别的工厂暂时不提。
        if submission.group_status not in {"sent", "skipped", "uncertain"}:
            if wrong := [text for approval in approvals if _alive(approval) and (text := _not_as_submitted(approval))]:
                return self._stop(submission, "；".join(wrong), ask_others=False)

        if not all(approval.status in {"waiting_click", "launching"} for approval in approvals):
            self._schema()

        # 重新提交的：先把这几行上一次的审批状态、链接和图清掉。
        clear = submission.detail.get("clear") or []
        if clear:
            self._save(submission, step="clear")
            self._assert_lease()
            self.table.clear_approval(clear[0]["recordId"], clear[0]["url"], clear[0]["files"])
            self._save(submission, detail={**submission.detail, "clear": clear[1:]})
            return MORE

        # 1. 全部行写进备货表；有一行不成就全部停。
        synced = list(submission.detail.get("synced", []))
        for approval in approvals:
            for item in items[approval.id]:
                if item.plan_id in synced:
                    continue
                submission.step = "sync"
                self._sync(submission, item.plan_id)
                self._save(submission, step="sync", detail={**submission.detail, "synced": [*synced, item.plan_id]})
                return MORE

        # 2. 从表里读回来定主行、存数据；两个及以上货品时主行备注加一句。
        for approval in approvals:
            if not approval.snapshot:
                self._settle(approval, items[approval.id])
                return MORE
            if len(items[approval.id]) > 1 and not approval.progress.get("noted"):
                self._sync(submission, approval.main_plan_id)
                self._progress(approval, noted=True)
                return MORE

        launching = next((approval for approval in approvals if approval.status == "launching"), None)
        if launching is not None:
            return self._check_launching(submission, launching, items[launching.id])
        for approval in approvals:
            if approval.status == "uncertain":
                return self._stop(submission, approval.error, status="uncertain")
            if approval.status == "failed":
                return self._stop(submission, approval.error)

        # 3、4. 附图、写标记。
        for approval in approvals:
            if approval.status != "preparing":
                continue
            if not approval.progress.get("images"):
                self._save(submission, step="image")
                self._images(approval, items[approval.id])
                return MORE
            if not approval.progress.get("marked"):
                self._save(submission, step="mark")
                return self._mark(submission, approval, items[approval.id])

        # 6. 已经发起的，给其他行写标记和链接。
        for approval in approvals:
            if approval.status == "launched" and not approval.progress.get("followers"):
                self._save(submission, step="follow")
                self._followers(approval, items[approval.id])
                return MORE

        # 5. 发起前再核对一遍；系统发起的逐张来，本人点的全部备好再一起等。
        for approval in approvals:
            if approval.status != "preparing":
                continue
            states = self.table.approval_states([item.record_id for item in items[approval.id]])
            state = states[items[approval.id][0].record_id]
            self._remember_quantity(approval, state)
            asked = approval.mode == "click"  # 本人点的：标记写上以后，点了就算数
            expected = _wait_mark(len(items[approval.id])) if asked else LAUNCHING_MARK
            if strays := self._strays(approval, items[approval.id], states):
                return self._stop_on_strays(submission, approval, strays, state[1])
            if state[1]:
                if asked:
                    self._launched(approval, state)
                else:
                    self._clicked_early(approval, state)
                return MORE
            if state[0] not in {expected, HOLD_MARK}:
                raise InventoryApiError(
                    f"{main_no(approval)} 这一行的审批状态是“{state[0]}”，没有发起审批", code="conflict", status=409)
            self._verify(approval, items[approval.id])
            if state[0] == HOLD_MARK:  # 停过、又核对通过了：把原来那句写回去
                self._assert_lease()
                self.table.mark(items[approval.id][0].record_id, expected, previous=(HOLD_MARK,))
            if approval.mode == "click":
                self._set(approval, status="waiting_click", progress={**approval.progress, "askedClick": True})
                detail = dict(submission.detail)
                detail.setdefault("waitingSince", self.now().isoformat())
                self._save(submission, step="click", detail=detail)
                return MORE
            return self._launch(submission, approval, items[approval.id])

        waiting = [approval for approval in approvals if approval.status == "waiting_click"]
        if waiting:
            return self._check_clicks(submission, waiting, items)

        # 7. 全部确认发起了才发群，整次只发一次。
        return self._send_group(submission, approvals, items)

    def _set(self, approval, **values) -> None:
        self._save(approval, **values)

    def _progress(self, approval, **values) -> None:
        self._set(approval, progress={**approval.progress, **values})

    def _settle(self, approval, items) -> None:
        plans = _plans_of(items)
        try:
            rows = self.table.read_rows(plans)
        except RowChanged as error:
            if hint := self.restore_hint(plans):
                raise InventoryApiError(
                    f"{hint}，再回复“继续”；要换数量，请取消后重新下指令", code="conflict", status=409
                ) from error
            raise
        main = next(plan for plan in plans if plan.id == rows[0]["planId"])
        row_suppliers = unique_suppliers(rows) or unique_suppliers([{"supplier": plan.supplier} for plan in plans])
        snapshot = {
            "mainNo": rows[0]["no"],
            "common": {
                "buyer": main.buyer, "operator": main.operator_name,
                "supplier": format_suppliers(row_suppliers),
                "suppliers": list(row_suppliers),
                "warehouse": main.warehouse, "department": main.department,
                "inspection": "是" if main.requires_inspection else "否",
            },
            "rows": rows,
        }
        digest = hashlib.sha256(
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        by_plan = {item.plan_id: item for item in items}
        with _write():
            self._assert_lease_locked()
            for position, row in enumerate(rows, start=1):
                item = by_plan[row["planId"]]
                item.position, item.record_id, item.record_no = position, row["recordId"], row["no"][:64]
                item.save(update_fields=["position", "record_id", "record_no"])
            approval.snapshot, approval.snapshot_sha256, approval.main_plan_id = snapshot, digest, main.id
            approval.save(update_fields=["snapshot", "snapshot_sha256", "main_plan_id", "updated_at"])

    def _page_names(self, approval) -> list[str]:
        return [page.file_name for page in image.pages(approval.snapshot, "")]

    def _earlier_names(self, approval) -> list[str]:
        """前面作废的每一次传过的图名：中间那次可能还没传图就又重做了。"""
        found, seen, current = [], set(), approval.replaces_id
        while current and current not in seen:
            seen.add(current)
            old = ReplenishmentApproval.objects.filter(id=current).first()
            if old is None:
                break
            if old.snapshot:
                found += self._page_names(old)
            current = old.replaces_id
        return found

    def _images(self, approval, items) -> None:
        names_ = self._page_names(approval)
        replaceable = self._earlier_names(approval)
        if names_ and (replaceable or not self.table.attached(items[0].record_id, names_)):
            generated = self.now().astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M")
            options = {"renderer": self.renderer} if self.renderer else {}
            files = image.render(approval.snapshot, generated, **options)
            self._set(approval, image_sha256=[hashlib.sha256(content).hexdigest() for _, content in files])
            self._assert_lease()
            self.table.attach(items[0].record_id, files, replaceable=replaceable)
        self._progress(approval, images=True)

    def _mark(self, submission, approval, items) -> str:
        """先核对，再写别的行，最后才让主行出现“待发起”。"""
        number = main_no(approval)
        states = self.table.approval_states([item.record_id for item in items])
        main_url = states[items[0].record_id][1]
        if strays := self._strays(approval, items, states):
            return self._stop_on_strays(submission, approval, strays, main_url)
        if main_url:
            self._clicked_early(approval, states[items[0].record_id])
            return MORE
        self._verify(approval, items)
        if len(items) > 1:
            self._assert_lease()
            if self.table.mark_many([(item.record_id, _follower_mark(number), "", ()) for item in items[1:]]):
                raise InventoryApiError(
                    "备货表这一行的审批状态或审批单已经有内容，没有覆盖", code="conflict", status=409)
        own = (_wait_mark(len(items)), LAUNCHING_MARK, HOLD_MARK)
        if approval.mode == "click":  # 这几个字一写上就可能有人点，先记下
            self._progress(approval, askedClick=True)
        try:
            self._assert_lease()
            self.table.mark(items[0].record_id, own[0] if approval.mode == "click" else LAUNCHING_MARK, previous=own)
        except InventoryApiError as error:
            if error.status != 409:
                if approval.mode == "click":
                    self._assert_lease()
                    try:
                        state = self.table.approval_state(items[0].record_id)
                    except InventoryApiError:
                        state = None
                    if state and state[1]:
                        self._clicked_early(approval, state)
                        return MORE
                    if state and state[0] == own[0]:
                        self._progress(approval, marked=True)
                        return MORE
                    self._progress(approval, askedClick=False)  # 没写成，不问发起了没有
                raise
            self._progress(approval, askedClick=False)  # 那一格里是别人的字，没写
            found = states[items[0].record_id][0]
            raise InventoryApiError(
                f"{number} 那一行的审批状态是“{found}”，不是这次写的，没有覆盖。"
                "请在备货表把这一行的审批状态清空后回复“继续”", code="conflict", status=409) from error
        self._progress(approval, marked=True)
        return MORE

    def _hold(self, approval) -> None:
        """主行上是系统让人点（或系统正要点）的那句话时，改成“先不要点”。改不了只记日志。"""
        self._assert_lease()
        items = items_of(approval)
        if not items or not items[0].record_id:
            return
        try:
            status, url = self.table.approval_state(items[0].record_id)
            if not url and status in {_wait_mark(len(items)), LAUNCHING_MARK}:
                self._schema()
                self._assert_lease()
                self.table.mark(items[0].record_id, HOLD_MARK, previous=(status,))
        except InventoryApiError:
            logger.warning("replenishment_hold_mark_failed", exc_info=True)

    def _strays(self, approval, items, states) -> list:
        """主行以外的行出现别的审批单，说明有人点错了行。

        主行还没发起时，别的行有不是系统写的字也算。点错的那张撤销或被拒以后，这一行清掉、
        把系统那句话补回来。返回还不对的行。
        """
        number, wrong = main_no(approval), []
        main_url = states[items[0].record_id][1] or approval.approval_url
        launched = bool(main_url) or approval.status == "launched"  # 本人说已发起时可能还没有链接
        for item in items[1:]:
            status, url = states[item.record_id]
            if url and url == main_url:
                continue
            if not url and (launched or status in {"", _follower_mark(number)}):
                continue
            if status not in self.table.config.rejected:
                wrong.append(item)
                continue
            self._schema()
            self._assert_lease()
            self.table.clear_approval(item.record_id, url, [])
            self._assert_lease()
            if approval.status == "launched":
                self.table.mark(item.record_id, _followed_mark(number), url=approval.approval_url)
            else:
                self.table.mark(item.record_id, _follower_mark(number))
        return wrong

    def _stop_on_strays(self, submission, approval, strays, main_url: str) -> str:
        codes = {row["planId"]: row["productCode"] for row in approval.snapshot["rows"]}
        rows = "、".join(f"{item.record_no}（{codes.get(item.plan_id, '')}）" for item in strays)
        if main_url:
            what = (f"主行和{rows} 那一行都有审批单，可能点错了行、发起了两张。群消息还没发。"
                    "请到钉钉撤销多出来的那张")
        else:
            what = (f"{rows} 那一行有审批单或状态不是系统写的，可能点错了行。系统没有再发起，群消息还没发。"
                    "请到钉钉撤销那张单")
            self._hold(approval)
        then = "" if maybe_clicked(approval) and not main_url else "，撤销后回复“继续”"
        return self._stop(submission, f"{main_no(approval)} 这张审批里，{what}{then}")

    def _stop_on_rejected(self, submission, rejected, has_rest: bool) -> str:
        """发群前发现已经驳回或撤销：先停下，确认人选了重新提交还是取消，剩下的再发。"""
        texts = []
        for approval, status in rejected:
            number = main_no(approval)
            word = "已撤销" if status == "已撤销" else "被驳回"
            texts.append(f"{number} 的审批{word}，群消息还没发。回复“重新提交 {number}”或“取消 {number} 的计划”")
            self._set(approval, approval_status=status[:64],  # 这里说过了，定时检查不再另发一遍
                      reject_notified_at=approval.reject_notified_at or self.now(),
                      approval_checked_at=self.now())
        tail = "，处理完回复“继续”发剩下的" if has_rest else ""
        return self._stop(submission, "；".join(texts) + tail)

    def _differences(self, approval, items) -> str:
        """发起之后：计划、备货表和审批单上的数还一样吗。不一样时说清是哪一行。"""
        plans = _plans_of(items)
        stored = {row["planId"]: row for row in approval.snapshot["rows"]}
        gone = [f"{stored[plan.id]['no']} 已经{'取消' if plan.status == 'cancelled' else '完成'}"
                for plan in plans if plan.status != "confirmed"]
        if gone:
            return "、".join(gone)
        try:
            rows = self.table.read_rows(plans)
        except RowChanged:
            mismatched = self.table.mismatched_plans(plans)
            if mismatched:
                plan = mismatched[0][0]
                return f"{stored[plan.id]['no']}（{plan.product_code}）在备货表和系统里的数对不上"
            return "备货表和系统里的数对不上"
        default_supplier = str(((approval.snapshot or {}).get("common") or {}).get("supplier") or "").strip()
        before = _comparable(approval.snapshot["rows"], default_supplier=default_supplier)
        after = _comparable(rows, default_supplier=default_supplier)
        changed = []
        for key, row in before.items():
            now = after.get(key)
            if now == row:
                continue
            if now and now["quantity"] != row["quantity"]:
                changed.append(f"{row['no']} 的数量后来改过（{row['quantity']:g} → {now['quantity']:g}）")
            else:
                changed.append(f"{row['no']} 后来改过")
        return "、".join(changed)

    def _verify(self, approval, items) -> None:
        number = main_no(approval)
        plans = _plans_of(items)
        asked = maybe_clicked(approval) or awaiting_answer(approval)

        def stale(fact: str, advice: str) -> DataChanged:
            """叫过人点的只说事实，后面接着问发起了没有。"""
            return DataChanged(fact if asked else f"{fact}，没有发起审批{advice}", approval)

        if any(plan.status != "confirmed" for plan in plans):
            raise stale(f"{number} 里有计划已经取消或完成", "。回复“重新出图”按剩下的计划重做")
        try:
            rows = self.table.read_rows(plans)
        except RowChanged as error:
            if asked and items and items[0].record_id:
                try:
                    self._remember_quantity(approval, self.table.approval_state(items[0].record_id))
                except InventoryApiError:
                    pass
            hint = self.restore_hint(plans)
            if not hint:  # 系统里改的数还没写过去，重新出图就会写
                raise stale(f"备货表刚被改过，图已不对（{error}）", "。回复“重新出图”按现在的数量重做") from error
            fact = f"{number} 的备货表刚被改过，图已不对"
            if asked:
                # 没确认发起了没有之前，不叫人把主行的数改回去。
                others = [plan for plan in plans if plan.id != approval.main_plan_id]
                other_hint = self.restore_hint(others) if others else ""
                message = f"{fact}。{other_hint}" if other_hint else fact
                raise DataChanged(message, approval, restore=hint) from error
            raise DataChanged(
                f"{fact}，没有发起审批。{hint}，再回复“继续”；要换数量，请取消后重新下指令",
                approval, restore=hint) from error
        default_supplier = str(((approval.snapshot or {}).get("common") or {}).get("supplier") or "").strip()
        before = _comparable(approval.snapshot["rows"], default_supplier=default_supplier)
        after = _comparable(rows, default_supplier=default_supplier)
        if asked and approval.main_plan_id in after:
            main_qty = after[approval.main_plan_id]["quantity"]
            expected = _expected_main_quantity(approval)
            if expected is not None and main_qty != expected and "sawOtherQuantity" not in approval.progress:
                from .replenishment_table import State
                self._remember_quantity(approval, State("", "", main_qty))
        changed = [before[key]["no"] for key in before if before[key] != after.get(key)]
        if changed:
            raise stale(f"{'、'.join(changed)} 刚被改过，图已不对", "。回复“重新出图”按现在的数量重做")
        names_ = self._page_names(approval)
        if names_ and not self.table.attached(items[0].record_id, names_):
            raise stale(f"{number} 的附图不在了", "")

    def restore_hint(self, plans) -> str:
        """有人直接改了备货表时，要改回什么。系统里的计划也改过的不算：重新写一遍就对了。"""
        changes = []
        for plan, quantity in self.table.mismatched_plans(plans):
            # 系统自己还没写成、或系统里的计划改过的，重新写一遍就对了，不叫人改表。
            if plan.dingtalk_sync_status != "synced" or plan.dingtalk_payload_sha256 != _plan_digest(plan):
                continue
            changes.append(f"{plan.product_code} 的数改回 {plan.planned_quantity}"
                           if quantity != plan.planned_quantity else f"{plan.product_code} 改过的内容改回去")
        return "请把表里 " + "、".join(changes) if changes else ""

    def _clicked_early(self, approval, state) -> None:
        """还没轮到发起、主行却已经有审批单：可能有人点过。不覆盖、不重发，交给人核对。"""
        self._set(approval, status="uncertain", progress={**_seen(approval, state), "askedClick": False}, error=(
            f"{main_no(approval)} 这一行已经有审批单了，系统没有再发起，群消息还没发。"
            "请看一下这张单对不对，对的话回复“已经发起了”")[:500])

    def _launched(self, approval, state: tuple[str, str], *, allowed: set[str] | None = None) -> bool:
        statuses = allowed if allowed is not None else {"uncertain", "launching", *NOT_LAUNCHED}
        with _write():
            self._assert_lease_locked()
            current = ReplenishmentApproval.objects.select_for_update().filter(id=approval.id).first()
            if current is None or current.status not in statuses:
                return False
            current.status, current.approval_status, current.approval_url = "launched", state[0][:64], state[1][:1000]
            current.launched_at, current.error = self.now(), ""
            current.progress = _seen(current, state)
            current.save(update_fields=[
                "status", "approval_status", "approval_url", "launched_at", "error", "progress", "updated_at"])
            approval.status, approval.approval_status, approval.approval_url = (
                current.status, current.approval_status, current.approval_url)
            approval.launched_at, approval.error, approval.progress = (
                current.launched_at, current.error, current.progress)
            bump_revision({"kind": "replenishment_approval_launched", "approvalId": current.id})
            return True

    def _launch(self, submission, approval, items) -> str:
        record_id, number = items[0].record_id, main_no(approval)
        self._save(submission, step="launch")
        with _write():
            self._assert_lease_locked()
            # 记上“发起中”才调用；别人已经记过就什么也不做。
            claimed = ReplenishmentApproval.objects.filter(id=approval.id, status="preparing").update(
                status="launching", launch_started_at=self.now(), updated_at=self.now())
        if not claimed:
            return MORE
        approval.refresh_from_db()
        try:
            execution_id = self.table.run_flow(record_id)
        except FlowRejected as error:
            state = self.table.approval_state(record_id)
            if state[1]:
                self._launched(approval, state)
                return MORE
            message = f"{number} 发起失败：{error}。回复“继续”后改为由你点按钮"
            self._set(approval, status="failed", error=message[:500])
            return self._stop(submission, message)
        except InventoryApiError as error:
            # 可能已经发起了。之后只看链接。
            self._set(approval, error=str(error)[:500])
            return MORE
        self._set(approval, execution_id=execution_id)
        return MORE

    def _check_launching(self, submission, approval, items) -> str:
        try:
            state = self.table.approval_state(items[0].record_id)
        except InventoryApiError:
            state = ("", "")
        if state[1]:
            self._launched(approval, state)
            return MORE
        if self.now() - approval.launch_started_at < LINK_WAIT:
            return WAIT
        message = (f"{main_no(approval)} 的审批不确定有没有发起，没有重发。请先不要点按钮，"
                   "到钉钉“审批 → 我发起的”里看有没有这张单")
        self._set(approval, status="uncertain", error=message[:500])
        return self._stop(submission, message, status="uncertain")

    def _check_clicks(self, submission, waiting, items) -> str:
        try:
            states = self.table.approval_states(
                [item.record_id for approval in waiting for item in items[approval.id]])
        except InventoryApiError:
            states = {}
        for approval in waiting if states else []:
            record_id = items[approval.id][0].record_id
            state = states[record_id]
            self._remember_quantity(approval, state)
            status, url = state
            if strays := self._strays(approval, items[approval.id], states):
                return self._stop_on_strays(submission, approval, strays, url)
            if url:
                self._launched(approval, state)
                return MORE
            try:  # 等的这段时间里数改过，别让人照着旧图点
                self._verify(approval, items[approval.id])
            except DataChanged:
                raise
            except InventoryApiError:
                continue  # 这次没读成，下次再看
            if status == HOLD_MARK:
                self._schema()
                self._assert_lease()
                self.table.mark(record_id, _wait_mark(len(items[approval.id])), previous=(HOLD_MARK,))
        if not submission.detail.get("waitingSince"):  # 刚回过“继续”，重新计时
            self._save(submission, detail={**submission.detail, "waitingSince": self.now().isoformat()})
        told = submission.detail.get("askedClick", [])
        if fresh := [approval for approval in waiting if approval.id not in told]:
            self._save(submission, detail=_with_notice(
                {**submission.detail, "askedClick": [*told, *(approval.id for approval in fresh)]},
                "click", _click_text(fresh, items)))
        since = datetime.fromisoformat(submission.detail["waitingSince"])
        if self.now() - since >= CLICK_WAIT:
            numbers = "、".join(main_no(approval) for approval in waiting)
            return self._stop(submission, f"{numbers} 等了 30 分钟还没看到审批链接，群消息还没发")
        self._save(submission, status="waiting_click")
        return WAIT

    def _followers(self, approval, items) -> None:
        number = main_no(approval)
        codes = {row["planId"]: row["productCode"] for row in approval.snapshot["rows"]}
        entries = [(item.record_id, _followed_mark(number), approval.approval_url, (_follower_mark(number),))
                   for item in items[1:]]
        failed: list[str] = []
        try:
            if entries:
                self._assert_lease()
                failed = self.table.mark_many(entries)
        except InventoryApiError:  # 整批没成：先按 25 行子分片写，仅失败分片逐行写
            for start in range(0, len(entries), 25):
                chunk = entries[start:start + 25]
                try:
                    self._assert_lease()
                    failed.extend(self.table.mark_many(chunk))
                except InventoryApiError:
                    for record_id, status, url, previous in chunk:
                        try:
                            self._assert_lease()
                            self.table.mark(record_id, status, url=url, previous=previous)
                        except InventoryApiError:
                            failed.append(record_id)
        failed_set = set(failed)
        unmarked = [codes.get(item.plan_id, item.plan_id) for item in items[1:] if item.record_id in failed_set]
        self._progress(approval, followers=True, unmarked=unmarked)

    def _send_group(self, submission, approvals, items) -> str:
        if submission.group_status in {"sent", "skipped"}:
            self._save(submission, status="completed", step="done", error="",
                       detail=_with_notice(submission.detail, "completed", _completed_text(submission, approvals)))
            return DONE
        if submission.group_status == "uncertain":
            return self._stop(submission, submission.error, status="uncertain")
        if approvals:
            self._schema()
        live, rejected = [], []
        for approval in approvals:  # 审批单上的数和群里要发的数得是同一份
            states = self.table.approval_states([item.record_id for item in items[approval.id]])
            status = states[items[approval.id][0].record_id][0]
            refused = status in self.table.config.rejected
            cancelled = not _alive(approval)
            # 这张不要了，也撤掉了（或本人说不跟了）：群里不再提它
            if cancelled and (refused or approval.progress.get("dropped")):
                continue
            if strays := self._strays(approval, items[approval.id], states):
                return self._stop_on_strays(submission, approval, strays, approval.approval_url or "已发起")
            number = main_no(approval)
            if refused:
                rejected.append((approval, status))
                continue
            if cancelled:
                return self._stop(submission, (
                    f"{number} 里的计划都取消了，但审批还有效，群消息还没发。请在钉钉撤销这张单，撤销后回复“继续”发剩下的"))
            if differs := self._differences(approval, items[approval.id]):
                plans = _plans_of(items[approval.id])
                closed = any(plan.status != "confirmed" for plan in plans)
                if closed:
                    message = (f"审批已发起，但{differs}，和审批单上的不一样，群消息还没发。"
                               f"请先在钉钉撤销这张审批，再回复“重新提交 {number}”。要换数量，请取消后重新下指令")
                elif hint := self.restore_hint(plans):
                    message = (f"审批已发起，但{differs}，和审批单上的不一样，群消息还没发。"
                               f"改回原来的数就回复“继续”；要重新提交请按顺序做："
                               f"1. 先在钉钉撤销这张审批；2. {hint.removeprefix('请')}；"
                               f"3. 再回复“重新提交 {number}”。要换数量，请取消后重新下指令")
                else:
                    message = (f"审批已发起，但{differs}，和审批单上的不一样，群消息还没发。"
                               f"改回原来的数就回复“继续”；要按现在的数重报："
                               f"先在钉钉撤销这张审批，再回复“重新提交 {number}”")
                return self._stop(submission, message)
            live.append(approval)
        if rejected:
            return self._stop_on_rejected(submission, rejected, bool(live))
        approvals = live
        plan_ids = [item.plan_id for approval in approvals for item in items[approval.id]]
        if not plan_ids:
            return self._stop(submission, "没有要发群的审批了，这次备货收掉了：群消息没发。", status="cancelled")
        key = group_key(submission)
        self._save(submission, status="running", step="group")
        earlier = ReplenishmentGroupDelivery.objects.filter(idempotency_key=key).first()
        if earlier is not None:  # 上次发完还没记账就停了：以发送记录为准
            if earlier.status == "delivered":
                self._save(submission, group_status="sent", group_delivery_id=str(earlier.id),
                           detail={k: v for k, v in submission.detail.items() if k != "groupUnknownAt"})
                return MORE
            detail = dict(submission.detail)
            detail.setdefault("groupUnknownAt", self.now().isoformat())
            self._save(submission, group_status="uncertain", detail=detail)
            return self._stop(submission, GROUP_UNKNOWN, status="uncertain")
        wanted = set(plan_ids)
        replaces = submission.detail.get("replaces")
        # 重新提交的单本来就发过一次，只认登记以后别处又发的。
        since = {"created_at__gte": submission.created_at} if replaces else {}

        def sent_elsewhere() -> set[str]:
            already = ReplenishmentGroupDelivery.objects.exclude(idempotency_key=key).filter(
                status__in=["delivered", "sending", "uncertain"], **since).values_list("plan_ids", flat=True)
            return {plan_id for ids in already.iterator(chunk_size=200) for plan_id in wanted & set(ids or [])}

        def refuse_if_sent() -> None:  # 组消息这几秒里网页也可能发了，占发送记录时再查一次
            self._assert_lease_locked()
            if sent_elsewhere():
                raise _SentElsewhere()

        sent_before = sent_elsewhere()
        if sent_before:
            if sent_before == wanted:
                self._save(submission, group_status="skipped")
                return MORE
            codes = {row["planId"]: row["productCode"]
                     for approval in approvals for row in approval.snapshot["rows"]}
            sent_list = [codes[plan_id] for plan_id in plan_ids if plan_id in sent_before]
            rest_list = [codes[plan_id] for plan_id in plan_ids if plan_id not in sent_before]
            sent = f"{'、'.join(sent_list[:12])} 等 {len(sent_list)} 款" if len(sent_list) > 15 else "、".join(sent_list)
            rest = f"{'、'.join(rest_list[:12])} 等 {len(rest_list)} 款" if len(rest_list) > 15 else "、".join(rest_list)
            return self._stop(submission, (
                f"审批已发起。{sent} 之前单独发过备货群，{rest} 没有发过，系统没有发群消息。"
                "请在备货计划页面把没发的发到群里，发完回复“继续”"))
        footer = "审批：" + "、".join(
            f"{main_no(approval)}（{len(items[approval.id])} 个货品）" for approval in approvals
        ) + "，审批中，通过后再下单"
        try:
            preview = build_group_preview(
                plan_ids, APPROVED_GROUP_NAME, APPROVED_ROBOT_NAME, gateway=self.group, footer=footer,
                header=resubmit_header(replaces, self) if replaces else "", max_plan_count=MAX_ROWS)
            preview["previewToken"] = key
            delivered = _deliver_preview(preview, submission.confirmed_by, self.group, guard=refuse_if_sent)
        except _SentElsewhere:
            return MORE  # 下一步重新看哪些发过了
        except _LeaseLost:
            raise
        except Exception as error:
            reason = str(error) if isinstance(error, InventoryApiError) else "钉钉群消息发送出错"
            sent_maybe = ReplenishmentGroupDelivery.objects.filter(idempotency_key=key).exclude(
                status="delivered").exists()
            if sent_maybe:
                detail = dict(submission.detail)
                detail.setdefault("groupUnknownAt", self.now().isoformat())
                self._save(submission, group_status="uncertain", detail=detail)
                return self._stop(submission, GROUP_UNKNOWN, status="uncertain")
            self._save(submission, group_status="failed")
            return self._stop(submission, f"审批已发起，群消息没发成：{reason}。回复“继续”只补发群消息")
        # 发的时候停太久（电脑睡了），别处可能已把这次记成“不确定”；回执拿到了就接着收尾。
        with _write():
            current = ReplenishmentSubmission.objects.select_for_update().get(id=submission.id)
            if current.group_status not in {"sent", "skipped"} and current.status in {"running", "uncertain"}:
                current.group_status = "sent"
                current.group_delivery_id = str(delivered["deliveryId"])
                current.status = "running"
                current.error = ""
                current.detail = {k: v for k, v in current.detail.items() if k != "groupUnknownAt"}
                current.save(update_fields=[
                    "group_status", "group_delivery_id", "status", "error", "detail", "updated_at"])
        return MORE


def _alive(approval) -> bool:
    """这张审批里还有没有要做的事。"""
    if approval.progress.get("dropped"):  # 驳回以后本人说不跟了
        return False
    if approval.status in {"launching", "uncertain"}:
        return True
    statuses = {plan.status for plan in _plans_of(items_of(approval))}
    if approval.status == "launched":  # 发起过的：计划到货完成了也还要发群
        return statuses != {"cancelled"}
    return "confirmed" in statuses


def resubmit_header(replaces: dict, engine: Engine) -> str:
    """重新提交那条群消息的第一行。原来那条里还有别的单时，不能说代替整条。"""
    sent_at = replaces.get("groupAt")
    old = ReplenishmentApproval.objects.filter(id=replaces["approvalId"]).first()
    number = main_no(old) if old else ""
    listed = [  # 原来那条消息里的另外几张：发过群的都发起过
        item for item in ReplenishmentApproval.objects.filter(
            submission_id=replaces["submissionId"], launched_at__isnull=False).order_by("sequence", "id")
        if main_no(item) not in {number, ""}
    ]
    if not listed:
        return "重新提交，以这条为准" + (f"，代替 {sent_at} 的消息" if sent_at else "")
    latest = [(item, _latest_of(item)) for item in listed]  # 后来又重报过的，看最新那张
    records = {approval.id: items_of(approval)[0].record_id for _item, approval in latest
               if approval.status == "launched" and _alive(approval)}
    states = engine.table.approval_states(list(records.values())) if records else {}
    standing, coming, dropped = [], [], []
    for item, approval in latest:
        status = states.get(records.get(approval.id), (approval.approval_status, ""))[0]
        if not _alive(approval) or status in engine.table.config.rejected:
            dropped.append(main_no(approval))
        elif approval.id == item.id:
            standing.append(main_no(item))
        elif ReplenishmentSubmission.objects.filter(id=approval.submission_id).exclude(
                group_status__in=["sent", "skipped"]).exists():  # 重报了，它那条新消息还没发
            coming.append(main_no(item))
    def _fold_numbers(nums: list[str]) -> str:
        if len(nums) > 10:
            return f"{'、'.join(nums[:8])} 等 {len(nums)} 张"
        return "、".join(nums)

    where = f"{sent_at} 那条" if sent_at else "之前那条"
    notes = [f"{_fold_numbers(standing)} 不变"] if standing else []
    if coming:
        notes.append(f"{_fold_numbers(coming)} 也在重新提交，等新消息")
    if dropped:  # 不点名的话，采购会当成照旧
        notes.append(f"{_fold_numbers(dropped)} 没通过或不要了，先不要下单")
    head = f"{number} 重新提交，以这条为准"
    return f"{head}。{where}里的 {'；'.join(notes)}" if notes else f"{head}（{where}里只换掉 {number}）"


def _latest_of(approval: ReplenishmentApproval) -> ReplenishmentApproval:
    """这张审批重新提交过几次后，现在算数的那一张。"""
    while newer := ReplenishmentApproval.objects.filter(replaces_id=approval.id).order_by("-id").first():
        approval = newer
    return approval


def _click_text(waiting, items) -> str:
    rows = []
    for approval in waiting:
        code = next(row["productCode"] for row in approval.snapshot["rows"]
                    if row["planId"] == items[approval.id][0].plan_id)
        count = len(items[approval.id])
        rows.append(f"{main_no(approval)}（{code}" + (f"，共 {count} 个货品" if count > 1 else "") + "）")
    return f"备好了。请在备货表里点“备货流程发起”：{'、'.join(rows)} 那一行。点完会自动接着做。"


def group_key(submission: ReplenishmentSubmission) -> str:
    generation = int(submission.detail.get("groupGeneration", 0))
    return hashlib.sha256(f"replenishment-submission:{submission.id}:{generation}".encode("utf-8")).hexdigest()


def _approval(approval_id: int) -> tuple[ReplenishmentApproval, ReplenishmentSubmission]:
    approval = ReplenishmentApproval.objects.filter(id=approval_id).first()
    if approval is None:
        raise InventoryApiError("这张审批不存在", code="not_found", status=404)
    return approval, ReplenishmentSubmission.objects.get(id=approval.submission_id)


def resume(submission_id: str, actor_email: str) -> ReplenishmentSubmission:
    """停下的接着做。结果不确定的不走这里，要先核对。"""
    with _write():
        submission = ReplenishmentSubmission.objects.select_for_update().filter(id=submission_id).first()
        if submission is None:
            raise InventoryApiError("这次备货不存在", code="not_found", status=404)
        approvals = approvals_of(submission.id)
        if submission.status == "uncertain" or any(item.status == "uncertain" for item in approvals):
            raise InventoryApiError("结果还不确定，要先核对，不能直接继续", code="conflict", status=409)
        if submission.status != "stopped":
            raise InventoryApiError("这次备货现在不需要继续", code="conflict", status=409)
        for approval in approvals:
            if approval.status == "failed":  # 明确没发起成：改由本人点按钮
                approval.status, approval.mode, approval.error, approval.launch_started_at = "preparing", "click", "", None
                approval.progress = {key: value for key, value in approval.progress.items() if key != "marked"}
                approval.save(update_fields=[
                    "status", "mode", "error", "launch_started_at", "progress", "updated_at"])
        detail = {key: value for key, value in submission.detail.items()
                  if key not in {"waitingSince", "askedClick"}}
        submission.status, submission.error, submission.detail = "running", "", detail
        if submission.group_status == "failed":
            submission.group_status = ""
        submission.save(update_fields=["status", "error", "detail", "group_status", "updated_at"])
    return submission


def _unclear_group(submission_id: str) -> ReplenishmentSubmission:
    submission = ReplenishmentSubmission.objects.select_for_update().filter(
        id=submission_id, status="uncertain", group_status="uncertain").first()
    if submission is None:
        raise InventoryApiError("这次备货的群消息刚被处理过，没有执行", code="conflict", status=409)
    return submission


def confirm_group_sent(submission_id: str) -> None:
    """确认人说群里已经有了：按发过收尾，不再发。"""
    with _write():
        submission = _unclear_group(submission_id)
        delivery = ReplenishmentGroupDelivery.objects.filter(idempotency_key=group_key(submission)).first()
        if delivery is not None:
            if delivery.status != "delivered":
                delivery.status, delivery.error_code = "delivered", "confirmed_by_person"
                delivery.delivered_at = delivery.delivered_at or delivery.created_at
                delivery.save(update_fields=["status", "error_code", "delivered_at", "updated_at"])
            submission.group_delivery_id = str(delivery.id)
            bump_revision({"kind": "replenishment_group_delivered", "deliveryId": str(delivery.id)})
        submission.group_status, submission.status, submission.error = "sent", "running", ""
        submission.detail = {k: v for k, v in submission.detail.items() if k != "groupUnknownAt"}
        submission.save(update_fields=["group_delivery_id", "group_status", "status", "error", "detail", "updated_at"])


def settle_if_delivered(submission) -> bool:
    """发送记录写着已经发出的，按发过收尾，不重发。"""
    if not ReplenishmentGroupDelivery.objects.filter(
            idempotency_key=group_key(submission), status="delivered").exists():
        return False
    confirm_group_sent(submission.id)
    return True


def record_group_missing(submission_id: str, *, stop_because: str = "") -> None:
    """确认人说群里没有：上次那条记为没发出，换一个单号。给了原因就停着，不接着发。"""
    with _write():
        submission = _unclear_group(submission_id)
        key = group_key(submission)
        delivered = ReplenishmentGroupDelivery.objects.select_for_update().filter(
            idempotency_key=key, status="delivered").first()
        if delivered is not None:
            submission.group_delivery_id = str(delivered.id)
            submission.group_status, submission.status, submission.error = "sent", "running", ""
            submission.detail = {k: v for k, v in submission.detail.items() if k != "groupUnknownAt"}
            submission.save(update_fields=[
                "group_delivery_id", "group_status", "status", "error", "detail", "updated_at"])
            return
        ReplenishmentGroupDelivery.objects.filter(
            idempotency_key=key, status__in=["sending", "uncertain"],
        ).update(status="missing", updated_at=timezone.now())
        detail = {k: v for k, v in submission.detail.items() if k != "groupUnknownAt"}
        submission.detail = {
            **detail, "groupGeneration": int(detail.get("groupGeneration", 0)) + 1}
        submission.group_status, submission.error = "", stop_because[:500]
        submission.status = "stopped" if stop_because else "running"
        submission.save(update_fields=["detail", "group_status", "status", "error", "updated_at"])


def _uncertain(approval_id: int):
    approval, submission = _approval(approval_id)
    if approval.status != "uncertain":
        raise InventoryApiError("这张审批现在不是“结果不确定”", code="conflict", status=409)
    return approval, submission


def _reopen(submission) -> None:
    _save(submission, status="running", error="")


def declare_launched(approval_id: int, actor_email: str, *, engine: Engine) -> str:
    """回“已经发起了”。表里有链接就接着走；没有链接要再确认一次“只补发群消息”。"""
    approval, submission = _uncertain(approval_id)
    state = engine.table.approval_state(items_of(approval)[0].record_id)
    engine._remember_quantity(approval, state)
    if not state[1]:
        return "no_link"
    engine._launched(approval, state)
    _reopen(submission)
    return "launched"


def confirm_declared(approval_id: int, actor_email: str) -> None:
    """表里没有链接、人确认按已发起处理：关掉发起入口，记下是谁说的。"""
    approval, submission = _uncertain(approval_id)
    with _write():
        taken = ReplenishmentApproval.objects.filter(id=approval.id, status="uncertain").update(
            status="launched", declared_by=actor_email[:320], error="", launched_at=timezone.now(),
            updated_at=timezone.now())
        if not taken:
            raise InventoryApiError("这张审批刚被处理过", code="conflict", status=409)
        bump_revision({"kind": "replenishment_approval_launched", "approvalId": approval.id})
    _reopen(submission)


def check_not_launched(approval_id: int, *, engine: Engine) -> str:
    """回“没有发起”。先再读一遍；仍没有链接时调用方要重新出摘要、重新确认。"""
    approval, submission = _uncertain(approval_id)
    state = engine.table.approval_state(items_of(approval)[0].record_id)
    engine._remember_quantity(approval, state)
    if state[1]:
        engine._launched(approval, state)
        _reopen(submission)
        return "launched"
    return "no_link"


def relaunch(approval_id: int, actor_email: str) -> None:
    """重新确认之后才调用。发起前还会再读链接、核对各行。"""
    approval, submission = _uncertain(approval_id)
    with _write():
        taken = ReplenishmentApproval.objects.filter(id=approval.id, status="uncertain").update(
            status="preparing", error="", launch_started_at=None, execution_id="", updated_at=timezone.now())
        if not taken:
            raise InventoryApiError("这张审批刚被处理过", code="conflict", status=409)
    _reopen(submission)


def void(approval_id: int) -> None:
    """确定没发起、里面也没有要做的计划了：这张作废。"""
    with _write():
        if ReplenishmentApproval.objects.filter(id=approval_id, status__in=NOT_LAUNCHED).update(
                status="voided", updated_at=timezone.now()):
            ReplenishmentApprovalItem.objects.filter(approval_id=approval_id).update(active=False)


def rebuild(approval_id: int, actor_email: str, *, engine: Engine) -> None:
    """数或计划改过、要重新出图：这一张作废留底，还在途的计划重走一遍。要重新确认后才调用。

    只用于确定没发起过的：主行上已经有审批单就拒绝。
    """
    approval, submission = _approval(approval_id)
    if approval.status not in NOT_LAUNCHED:
        raise InventoryApiError("这张审批现在不能重新出图", code="conflict", status=409)
    items = items_of(approval)
    if items[0].record_id and engine.table.approval_state(items[0].record_id)[1]:
        raise InventoryApiError(f"{main_no(approval)} 已经有审批单了，不能重新出图", code="conflict", status=409)
    if maybe_clicked(approval):
        raise InventoryApiError(question(main_no(approval)), code="conflict", status=409)
    pairs = list(zip(items, _plans_of(items)))
    for item, plan in pairs:  # 重做到一半的那张还没读回表，行号记在计划上
        item.record_id = item.record_id or plan.dingtalk_record_id
    kept = [item for item, plan in pairs if plan.status == "confirmed"]
    removed = [item for item, plan in pairs if plan.status != "confirmed"]
    if not kept:
        raise InventoryApiError("里面没有还在途的计划了，没有可以重做的", code="conflict", status=409)
    if hint := engine.restore_hint([plan for _item, plan in pairs if plan.status == "confirmed"]):
        raise InventoryApiError(f"{main_no(approval)} 的备货表被改过。{hint}，再回复“继续”",
                                code="conflict", status=409)
    engine._hold(approval)  # 图要换了，这期间别让人点
    clear = []
    if removed:  # 行变了：剩下各行的旧标记和旧图清掉重写
        files = [*(engine._page_names(approval) if approval.snapshot else []), *engine._earlier_names(approval)]
        clear = [{"recordId": item.record_id, "url": "", "files": files if item.id == items[0].id else []}
                 for item in kept if item.record_id]
    plan_ids, old_ids = [item.plan_id for item in kept], {item.plan_id for item in items}
    with _write():
        taken = ReplenishmentApproval.objects.filter(
            id=approval.id, status__in=NOT_LAUNCHED).update(status="voided", updated_at=timezone.now())
        if not taken:
            raise InventoryApiError("这张审批刚被处理过", code="conflict", status=409)
        ReplenishmentApprovalItem.objects.filter(approval_id=approval.id).update(active=False)
        replacement = ReplenishmentApproval.objects.create(
            submission_id=submission.id, sequence=approval.sequence, main_plan_id=plan_ids[0],
            mode=approval.mode, status="preparing", replaces_id=approval.id)
        ReplenishmentApprovalItem.objects.bulk_create([
            ReplenishmentApprovalItem(approval_id=replacement.id, plan_id=plan_id, position=position)
            for position, plan_id in enumerate(plan_ids, start=1)
        ])
        detail = {key: value for key, value in submission.detail.items() if key != "waitingSince"}
        detail["synced"] = [plan_id for plan_id in detail.get("synced", []) if plan_id not in old_ids]
        if clear:
            detail["clear"] = [*detail.get("clear", []), *clear]
        submission.status, submission.error, submission.detail = "running", "", detail
        submission.save(update_fields=["status", "error", "detail", "updated_at"])
    removed_ids = list(dict.fromkeys(item.record_id for item in removed if item.record_id))
    if removed_ids:  # 退出去的那几行别留着“不用点”“待发起”
        try:
            states = engine.table.approval_states(removed_ids)
            entries = [
                (record_id, HOLD_MARK, "", (status,))
                for record_id in removed_ids
                if (status := states[record_id][0]) and not states[record_id][1] and status != HOLD_MARK
            ]
            if entries:
                engine.table.mark_many(entries)
        except InventoryApiError:
            logger.warning("replenishment_hold_mark_failed", exc_info=True)
