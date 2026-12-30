"""审批发出去以后：隔半小时读一次结果，驳回或撤销就私聊提醒确认人，由确认人决定后面怎么办。

系统自己不发群、不取消计划、不重新提交。三种后续都要先出摘要、输确认码。
"""
from __future__ import annotations

from datetime import time, timedelta
import hashlib
import json
import logging
import re

from django.utils import timezone

from sales.auth import Principal

from . import replenishment_run as run
from .dingtalk_group_message import (
    APPROVED_GROUP_NAME, APPROVED_ROBOT_NAME, purchase_notice_key, send_purchase_notice)
from .errors import InventoryApiError
from .models import (
    ReplenishmentApproval, ReplenishmentApprovalItem, ReplenishmentGroupDelivery, ReplenishmentSubmission)
from .replenishment_submit import compact_plan_lines, format_suppliers, names


PENDING = "审批中"
APPROVED = "审批通过"
CHECK_EVERY = timedelta(minutes=30)
_SENDING = timedelta(minutes=2)  # 发一条群消息最多半分钟；超过这么久还写着发送中，就是发的那次没做完
OPENS, CLOSES = time(9), time(21)
GIVE_UP = timedelta(days=60)
WORDS = ("notify", "resubmit", "cancel_plans")
STEPS = ("notify_purchase", "resubmit", "cancel_plans")
_STEP_OF = dict(zip(WORDS, STEPS))
logger = logging.getLogger(__name__)


# -- 给别处看的 ------------------------------------------------------------

def plan_ids_of(submission_id: str) -> list[str]:
    return [item.plan_id for approval in run.approvals_of(submission_id) for item in run.items_of(approval)]


def submitted_numbers(plan_ids: list[str]) -> dict[str, str]:
    """哪些计划已经随哪张审批发起出去了。"""
    by_approval: dict[int, list[str]] = {}
    for item in ReplenishmentApprovalItem.objects.filter(plan_id__in=plan_ids, active=True):
        by_approval.setdefault(item.approval_id, []).append(item.plan_id)
    found: dict[str, str] = {}
    for approval in ReplenishmentApproval.objects.filter(id__in=by_approval, status="launched"):
        for plan_id in by_approval[approval.id]:
            found[plan_id] = run.main_no(approval)
    return found


def with_submitted(payloads: list[dict]) -> list[dict]:
    numbers = submitted_numbers([item["id"] for item in payloads])
    return [{**item, "submittedApproval": numbers.get(item["id"], "")} for item in payloads]


# -- 定时读结果 ------------------------------------------------------------

def _own_mark(status: str) -> bool:
    """系统自己写进这一列的字，不是审批状态。"""
    return (not status or status in {run.LAUNCHING_MARK, run.HOLD_MARK} or status.startswith("待发起")
            or re.fullmatch(r"已?随 备货\d+ 一起提交(，不用点)?", status) is not None)


def _sent_at(submission) -> str:
    delivery = (ReplenishmentGroupDelivery.objects.filter(id=submission.group_delivery_id).first()
                if submission.group_delivery_id else None)
    if not delivery or not delivery.delivered_at:
        return ""
    return f"{delivery.delivered_at.astimezone(run.SHANGHAI):%m-%d %H:%M}"


def _facts(approval) -> tuple[list, str, int]:
    plans = run._plans_of(run.items_of(approval))
    supplier = (
        str(((approval.snapshot or {}).get("common") or {}).get("supplier") or "").strip()
        or format_suppliers([plan.supplier for plan in plans])
    )
    return plans, supplier, sum(plan.planned_quantity for plan in plans)


_UNCLEAR = "群消息不确定有没有发出。请先看群里：有就回“群里有了”，没有就回“群里没有”。"


def _group_unclear(approval) -> bool:
    return ReplenishmentSubmission.objects.filter(
        id=approval.submission_id, group_status="uncertain").exists()


def _rejection_text(approval, submission, status: str) -> str:
    plans, supplier, quantity = _facts(approval)
    number, waiting = run.main_no(approval), sum(plan.status == "confirmed" for plan in plans)
    word = "已撤销" if "撤销" in status else "被驳回"
    lines = [f"{number} 的审批{word}（{supplier}，{len(plans)} 个货品，{quantity} 件）。"]
    told = submission.group_status in {"sent", "skipped"}
    if submission.group_status == "sent":
        lines.append(f"群消息 {_sent_at(submission)} 已经发过，采购可能已经看到。")
    elif submission.group_status == "skipped":
        lines.append("这些计划之前单独发过备货群，采购可能已经看到。")
    elif submission.group_status == "uncertain":
        lines.append(_UNCLEAR)
    else:
        lines.append("群消息还没发。")
    lines.append(f"这 {waiting} 条计划还算在途，补货建议会少算这些数。" if waiting else "这批计划已经不算在途了。")
    if told:
        lines.append("回复「通知采购」：在群里 @采购，请先不要下单")
    if waiting:
        lines.append(f"回复「重新提交 {number}」：改好后重新出图、发起审批")
        lines.append(f"回复「取消 {number} 的计划」：不备了，不再算在途")
    return "\n".join(lines)


def _read(engine, records: list[str]) -> dict[str, tuple[str, str]]:
    """一次读完；整批读不出来时（比如某一行被删了）才一行行读，连着三行不成就不读了。"""
    try:
        engine._schema()
        return engine.table.approval_states(records)
    except InventoryApiError:
        logger.warning("replenishment_review_read_failed", exc_info=True)
    found, failed = {}, 0
    for record_id in records:
        try:
            found[record_id] = engine.table.approval_state(record_id)
            failed = 0
        except InventoryApiError:
            failed += 1
            if failed >= 3:
                break
    return found


def check(engine) -> None:
    now = engine.now()
    if not OPENS <= now.astimezone(run.SHANGHAI).time().replace(second=0, microsecond=0) <= CLOSES:
        return
    waiting = [
        approval for approval in ReplenishmentApproval.objects
        .filter(status="launched", reject_notified_at__isnull=True)
        .exclude(approval_status=APPROVED).order_by("id")[:200]
        if not approval.progress.get("expired")
    ]
    if not any((approval.approval_checked_at or approval.launched_at or approval.created_at) <= now - CHECK_EVERY
               for approval in waiting):
        return
    records = {}
    for approval in waiting:
        items = run.items_of(approval)
        if items and items[0].record_id:
            records[approval.id] = items[0].record_id
    states = _read(engine, list(records.values()))
    rejected = engine.table.config.rejected

    said: dict[str, list[str]] = {}
    with run._write():
        for approval in waiting:
            state = states.get(records.get(approval.id, ""))
            status = state[0] if state else ""
            number = run.main_no(approval)
            submission = ReplenishmentSubmission.objects.get(id=approval.submission_id)
            text, values = "", {"approval_checked_at": now}
            if state:
                values["approval_status"] = status[:64]
            if status in rejected:
                text = _rejection_text(approval, submission, status)
                values["reject_notified_at"] = now
            elif status != APPROVED:
                asked = approval.progress.get("asked", [])
                if status != PENDING and not _own_mark(status) and status not in asked:
                    text = f"{number} 的审批状态变成“{status}”，请看一下"
                    values["progress"] = {**approval.progress, "asked": [*asked, status]}
                if now - (approval.launched_at or approval.created_at) >= GIVE_UP:
                    text = text or f"{number} 的审批 60 天了还没有结果，我不再跟了，请自己看一下"
                    values["progress"] = {**values.get("progress", approval.progress), "expired": True}
            run._save(approval, **values)
            if text:
                said.setdefault(submission.id, []).append(text)
        for submission_id, texts in said.items():
            submission = ReplenishmentSubmission.objects.select_for_update().get(id=submission_id)
            run._save(submission, detail=run._with_notice(submission.detail, "review", "\n\n".join(texts)))


# -- 私聊里的三句话 ---------------------------------------------------------

def _answer(text: str, step: str = "", approval_id: int = 0) -> dict[str, object]:
    return {"handled": True, "text": text,
            "followup": {"step": step, "approvalId": approval_id} if step else None}


def _mine(actor_email: str, statuses=("launched", "voided")) -> list[ReplenishmentApproval]:
    submissions = ReplenishmentSubmission.objects.filter(confirmed_by=actor_email)
    return list(ReplenishmentApproval.objects.filter(
        submission_id__in=submissions.values_list("id", flat=True), status__in=statuses).order_by("-id")[:200])


def _notified_at(approval) -> str:
    delivery = ReplenishmentGroupDelivery.objects.filter(id=approval.purchase_notice_delivery_id).first()
    return f"{delivery.created_at.astimezone(run.SHANGHAI):%m-%d %H:%M}" if delivery else ""


def _refresh(approval, engine) -> str:
    """确认人点了名：现读一次这张的结果。读到没通过就记下，不再另外提醒。"""
    state = engine.table.approval_state(run.items_of(approval)[0].record_id)
    values = {"approval_status": state[0][:64], "approval_checked_at": engine.now()}
    if state[0] in engine.table.config.rejected:
        values["reject_notified_at"] = approval.reject_notified_at or engine.now()
        if state[1]:
            values["approval_url"] = state[1][:1000]
    run._save(approval, **values)
    return state[0]


def _give_up(approval, word: str) -> dict[str, object] | None:
    """审批没通过、里面的计划又都结束了，而群还没发：没什么可重报或取消的，把这张放下。计划一条不改。"""
    submission = ReplenishmentSubmission.objects.get(id=approval.submission_id)
    if submission.status in {"completed", "cancelled"} or submission.group_status in {"sent", "skipped", "uncertain"}:
        return None
    if ReplenishmentGroupDelivery.objects.filter(
        idempotency_key=run.group_key(submission), status__in=["sending", "delivered", "uncertain"],
    ).exists():
        return _answer("群消息正在发或已经发出，请稍等看一下群里，没有收掉。")
    number = run.main_no(approval)
    if word == "resubmit":
        return _answer(f"{number} 里的计划都已经取消或完成了，没有可以重新提交的。"
                       f"回复“取消 {number} 的计划”结束这张（计划不会改）。")
    with run._write():
        submission = ReplenishmentSubmission.objects.select_for_update().get(id=approval.submission_id)
        if submission.status in {"completed", "cancelled"} or submission.group_status in {"sent", "skipped", "uncertain"}:
            return None
        if ReplenishmentGroupDelivery.objects.filter(
            idempotency_key=run.group_key(submission), status__in=["sending", "delivered", "uncertain"],
        ).exists():
            return _answer("群消息正在发或已经发出，请稍等看一下群里，没有收掉。")
        run._save(approval, progress={**approval.progress, "dropped": True})
        others = [item for item in run.approvals_of(submission.id) if item.id != approval.id and run._alive(item)]
        if not others:
            run._save(submission, status="cancelled", error="")
    ending = "回复“继续”发剩下的" if others else "这次备货收掉了，群消息没发"
    return _answer(f"好的，{number} 不再跟了，{ending}。里面的计划已经取消或完成，没有改。")


def reply(word: str, number: str, actor_email: str, *, engine) -> dict[str, object]:
    mine = _mine(actor_email)
    named = [approval for approval in mine if not number or run.main_no(approval) == number]
    live = [approval for approval in named if approval.status == "launched"]
    if number and not live:
        current = _mine(actor_email, (*run.NOT_LAUNCHED, "launching", "uncertain"))
        replaced = {approval.id for approval in named if approval.status == "voided" and approval.launched_at}
        if any(run.main_no(item) == number and item.replaces_id not in replaced for item in current):
            return _answer(f"{number} 还没有发起审批。")
        if any(approval.status == "voided" for approval in named):
            if word == "cancel_plans" and any(
                item.replaces_id in replaced and not item.snapshot for item in current
            ):
                return _answer(
                    f"{number} 已经在重新提交了（还没建好审批快照）。"
                    "如需换数量，请先在备货计划页取消计划，本次重新提交会自动收掉。")
            return _answer(f"{number} 已经在重新提交了，不用再发。")
        return _answer(f"没有找到你提交过的{number}。")
    if word == "notify":
        if number and _group_unclear(live[0]):
            return _answer(f"{_UNCLEAR}答完再回“通知采购 {number}”。")
        return _notify_asked(live, number, engine)
    approval = live[0]
    status = _refresh(approval, engine)
    waiting = [plan for plan in _facts(approval)[0] if plan.status == "confirmed"]
    if (not waiting and word in {"cancel_plans", "resubmit"} and status in engine.table.config.rejected
            and (dropped := _give_up(approval, word))):
        return dropped
    if word == "cancel_plans" and not waiting:
        return _answer(f"{number} 里没有还在途的计划了。")
    if status not in engine.table.config.rejected:
        if word == "resubmit":
            return _answer(f"{number} 的审批状态是“{status or '空'}”，只有驳回或撤销后才能重新提交。")
        return _answer(f"{number} 的审批还没有被驳回或撤销。要取消计划，请在备货计划页面操作。")
    if not waiting:
        return _answer(f"{number} 里没有还在途的计划了，没有可以重新提交的。")
    if word == "resubmit" and _group_unclear(approval):  # 写不写“代替”要看上次发没发出去
        return _answer(f"{_UNCLEAR}答完再回“重新提交 {number}”。")
    return _answer(
        f"{number} 要{'重新提交' if word == 'resubmit' else '取消计划'}，请看下面这份确认。",
        _STEP_OF[word], approval.id)


def _refresh_open(live, engine) -> None:
    """没点名哪一张：还没定论的、记着没通过的，一起现读一遍。"""
    wanted = {
        run.items_of(approval)[0].record_id: approval for approval in live
        if approval.approval_status != APPROVED and not approval.purchase_notice_delivery_id
    }
    if not wanted:
        return
    states = _read(engine, list(wanted))
    for record_id, approval in wanted.items():
        if record_id not in states:
            continue
        status, url = states[record_id]
        values = {"approval_status": status[:64], "approval_checked_at": engine.now()}
        if status in engine.table.config.rejected:
            values["reject_notified_at"] = approval.reject_notified_at or engine.now()
            if url:
                values["approval_url"] = url[:1000]
        run._save(approval, **values)


def _notify_asked(live, number: str, engine) -> dict[str, object]:
    was = [approval for approval in live if approval.approval_status in engine.table.config.rejected]
    if number:
        _refresh(live[0], engine)
    else:
        _refresh_open(live, engine)
    rejected = [approval for approval in live
                if approval.approval_status in engine.table.config.rejected]
    if not rejected:
        if not number:
            if was:
                told = "、".join(f"{run.main_no(item)} 现在是“{item.approval_status or '空'}”" for item in was[::-1])
                return _answer(f"这会儿又读了一遍：{told}，不用通知采购。")
            return {"handled": False, "text": "", "followup": None}
        return _answer(f"{number} 的审批没有被驳回或撤销，不用通知采购。")
    pending = [approval for approval in rejected if not approval.purchase_notice_delivery_id]
    if not pending:
        return _answer(f"已经通知过采购了（{_notified_at(rejected[0])}），不再发第二次。")
    if len(pending) > 1:
        listed = "、".join(run.main_no(approval) for approval in reversed(pending))
        first = run.main_no(pending[-1])
        return _answer(f"有 {len(pending)} 张没通过：{listed}。回复“通知采购 {first}”这样指明哪一张。")
    submission = ReplenishmentSubmission.objects.get(id=pending[0].submission_id)
    if submission.group_status == "uncertain":
        return _answer(f"{_UNCLEAR}答完再回“通知采购”。")
    if submission.group_status not in {"sent", "skipped"}:
        return _answer("群消息还没发过，不用通知采购。")
    return _answer(f"要在群里说{run.main_no(pending[0])} 没通过，请看下面这份确认。",
                   "notify_purchase", pending[0].id)


# -- 确认前看的摘要、确认后执行 ----------------------------------------------

def _target(step: str, approval_id: int, actor_email: str, engine):
    approval = ReplenishmentApproval.objects.filter(id=approval_id).first()
    submission = approval and ReplenishmentSubmission.objects.filter(
        id=approval.submission_id, confirmed_by=actor_email).first()
    if not submission:
        raise InventoryApiError("这张审批不存在", code="not_found", status=404)
    number = run.main_no(approval)
    if approval.status != "launched":
        raise InventoryApiError(f"{number} 刚被处理过，没有执行", code="conflict", status=409)
    if step == "notify_purchase":
        _refresh(approval, engine)
    if step == "resubmit":
        if submission.group_status == "uncertain":
            raise InventoryApiError(f"{_UNCLEAR}答完再重新提交", code="conflict", status=409)
        _refresh(approval, engine)
    if approval.approval_status not in engine.table.config.rejected:
        raise InventoryApiError(f"{number} 的审批没有被驳回或撤销，没有执行", code="conflict", status=409)
    if step == "notify_purchase":
        if approval.purchase_notice_delivery_id:
            raise InventoryApiError(f"{number} 已经通知过采购了，不再发第二次", code="conflict", status=409)
        if submission.group_status not in {"sent", "skipped"}:
            raise InventoryApiError("群消息还没发过，不用通知采购", code="conflict", status=409)
    elif not any(plan.status == "confirmed" for plan in _facts(approval)[0]):
        raise InventoryApiError(f"{number} 里没有还在途的计划了", code="conflict", status=409)
    return approval, submission


def _buyers(plans) -> list[str]:
    return list(dict.fromkeys(name for plan in plans for name in names(plan.buyer)))


def _notice_body(number: str) -> str:
    return f"{number} 审批没通过，请先不要下单。已经下单的请说一声。"


def preview(step: str, approval_id: int, actor_email: str, *, engine) -> dict[str, object]:
    approval, submission = _target(step, approval_id, actor_email, engine)
    number = run.main_no(approval)
    plans, _supplier, _quantity = _facts(approval)
    waiting = [plan for plan in plans if plan.status == "confirmed"]
    total = sum(plan.planned_quantity for plan in waiting)
    mentions = " ".join("@" + name for name in _buyers(plans))
    if step == "notify_purchase":
        lines = [
            f"影响：由「{APPROVED_ROBOT_NAME}」在「{APPROVED_GROUP_NAME}」发 1 条，只发这一次，发出后系统收不回。",
            f"内容：{mentions} {_notice_body(number)}",
        ]
    elif step == "resubmit":
        fixed_head = [
            f"影响：重新走一遍{number}（{len(waiting)} 个货品，{total} 件）：清掉备货表里原来的审批状态和链接，"
            "重新出图、发起审批、发群消息。审批和群消息发出后系统收不回。",
            "注意：原来那次作废留底。要改的内容请先改好。",
        ]
        fixed_tail = [
            "发群消息：1 条，第一行写“" + run.resubmit_header({
                "submissionId": submission.id, "approvalId": approval.id, "groupAt": _sent_at(submission),
            }, engine) + "”"
            if submission.group_status in {"sent", "skipped"} else "发群消息：1 条（原来那次群里还没发过）",
        ]
        entries = [(plan.product_code, plan.planned_quantity, "") for plan in waiting]
        digest_hex = hashlib.sha256(
            json.dumps(
                [(plan.id, plan.product_code, int(plan.planned_quantity), None) for plan in waiting],
                ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        budget = max(200, 1720 - sum(len(line) + 1 for line in (*fixed_head, *fixed_tail)))
        rows = compact_plan_lines(entries, budget=budget, digest_hex=digest_hex)
        lines = [*fixed_head, *rows, *fixed_tail]
    else:
        from .arrivals import describe, is_tracked

        fixed_head = [
            f"影响：取消 {len(waiting)} 条备货计划（{number}，{total} 件），不再算在途。"
            "审批单和发过的群消息不会变。",
        ]
        tracked_waiting = [plan for plan in waiting if is_tracked(plan.warehouse)]
        described = describe(tracked_waiting) if tracked_waiting else {}
        entries = []
        digest_rows = []
        for plan in waiting:
            received = described[plan.id]["receivedQuantity"] if plan.id in described else None
            tail = f"｜已到 {received} 件" if received else ""
            entries.append((plan.product_code, plan.planned_quantity, tail))
            digest_rows.append((plan.id, plan.product_code, int(plan.planned_quantity), received))
        digest_hex = hashlib.sha256(
            json.dumps(digest_rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        budget = max(200, 1720 - sum(len(line) + 1 for line in fixed_head))
        rows = compact_plan_lines(entries, budget=budget, digest_hex=digest_hex)
        lines = [*fixed_head, *rows]
    return {"lines": lines}


def execute(
    step: str, approval_id: int, actor_email: str, *, engine, source_key: str = "",
    principal: Principal | None = None,
) -> dict[str, object]:
    if step == "resubmit":
        return {"text": _resubmit(approval_id, actor_email, source_key, engine)}
    approval, _submission = _target(step, approval_id, actor_email, engine)
    if step == "notify_purchase":
        return {"text": _notify(approval, actor_email, engine)}
    return {"text": _cancel(approval, principal or Principal(actor_email, actor_email, "operator", None))}


def _notify(approval, actor_email: str, engine) -> str:
    number, key = run.main_no(approval), purchase_notice_key(approval.id)
    plans = _facts(approval)[0]
    try:
        delivered = send_purchase_notice(
            approval.id, _notice_body(number), _buyers(plans), actor_email, gateway=engine.group)
    except Exception as error:
        record = ReplenishmentGroupDelivery.objects.filter(idempotency_key=key).first()
        if record is None:
            raise
        if record.status == "sending" and timezone.now() - record.updated_at < _SENDING:
            return "群里那条正在发，请稍等。"  # 不记“已经通知过”，等它有了结果再说
        logger.warning("replenishment_purchase_notice_unclear", exc_info=error)
        run._save(approval, purchase_notice_delivery_id=str(record.id))
        if record.status != "delivered":
            return "群里那条不确定有没有发出，没有重发。请先看群里有没有。"
    else:
        run._save(approval, purchase_notice_delivery_id=str(delivered["deliveryId"]))
    return f"已在群里 @采购：{number} 审批没通过，请先不要下单。"


def _resubmit(approval_id: int, actor_email: str, source_key: str, engine) -> str:
    if not source_key:
        raise InventoryApiError("备货回话无效")
    started = "已开始重新提交，做完在这里告诉你。"
    if ReplenishmentSubmission.objects.filter(source_key=source_key, confirmed_by=actor_email).exists():
        return started
    approval, submission = _target("resubmit", approval_id, actor_email, engine)
    items = run.items_of(approval)
    plans = run._plans_of(items)
    waiting = [plan for plan in plans if plan.status == "confirmed"]
    files = [*(engine._page_names(approval) if approval.snapshot else []), *engine._earlier_names(approval)]
    clear = [
        {"recordId": item.record_id, "url": approval.approval_url, "files": files if position == 0 else []}
        for position, item in enumerate(items) if item.record_id
    ]
    system = approval.mode == "system" and run.switches()["systemLaunch"]
    with run._write():
        taken = ReplenishmentApproval.objects.filter(id=approval.id, status="launched").update(
            status="voided", updated_at=engine.now())
        if not taken:
            raise InventoryApiError("这张审批刚被处理过", code="conflict", status=409)
        ReplenishmentApprovalItem.objects.filter(approval_id=approval.id).update(active=False)
        again = run.create_submission(
            source_key, actor_email, [plan.id for plan in waiting],
            confirmer_name=submission.confirmer_name, system_launch=False, resubmitting=True)
        fresh = run.approvals_of(again.id)[0]
        run._save(fresh, replaces_id=approval.id, mode="system" if system else "click")
        # 上一次群里说过了，新消息才写“代替”、才不按“单独发过”跳过。
        replaces = {} if submission.group_status not in {"sent", "skipped"} else {"replaces": {
            "submissionId": submission.id, "approvalId": approval.id, "groupAt": _sent_at(submission),
        }}
        run._save(again, detail={**again.detail, "clear": clear, **replaces})
        waiting_others = _close_if_empty(submission)
    if waiting_others:
        names_ = "、".join(run.main_no(item) for item in waiting_others if run.main_no(item))
        if names_:
            return f"{started}其余工厂（{names_}）会继续正常等待发起审批。"
    return started


def _close_if_empty(submission) -> list[ReplenishmentApproval]:
    """作废或取消一张审批后：没有在途计划就收掉；仍停着且其余审批无阻断的恢复跟进。"""
    submission = ReplenishmentSubmission.objects.select_for_update().get(id=submission.id)
    if submission.status == "completed" or submission.group_status in {"sent", "skipped", "uncertain"}:
        return []  # 群消息还没核对清楚的不收
    remaining = run.approvals_of(submission.id)
    open_plans = any(
        plan.status == "confirmed"
        for approval in remaining for plan in run._plans_of(run.items_of(approval)))
    if not open_plans:
        run._save(submission, status="cancelled", error="")
        return []
    if submission.status == "stopped" and not any(
        run._alive(approval) and run._not_as_submitted(approval) for approval in remaining
    ):
        detail = {k: v for k, v in submission.detail.items() if k != "waitingSince"}
        run._save(submission, status="running", error="", detail=detail)
    return [approval for approval in remaining if approval.status == "waiting_click" and run._alive(approval)]


def _cancel(approval, principal: Principal) -> str:
    """走平常的取消：已经到了一部分的，照到货核销的规则记下。"""
    from .arrivals import refresh_many_before_closing
    from .plans import update_plan

    waiting = [plan for plan in _facts(approval)[0] if plan.status == "confirmed"]
    refresh_many_before_closing(principal, waiting)
    with run._write():
        for plan in waiting:
            update_plan(plan.id, "cancelled", None, actor_email=principal.email)
        _close_if_empty(ReplenishmentSubmission.objects.get(id=approval.submission_id))
    return f"已取消 {len(waiting)} 条计划，它们不再算在途。审批单和发过的群消息不会变。"
