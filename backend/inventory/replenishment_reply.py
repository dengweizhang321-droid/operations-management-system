"""确认人在私聊里回的话：查这次备货到哪了、继续、结果不确定时怎么办、重新出图。

会再次对外做事的几种（只补发群消息、重新发起、重新出图）这里只给出摘要和执行两步，
中间由确认人看过摘要、输确认码。
"""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json

from django.utils import timezone

from sales.auth import Principal

from . import replenishment_review as review
from . import replenishment_run as run
from .dingtalk_group_message import APPROVED_GROUP_NAME, APPROVED_ROBOT_NAME
from .errors import InventoryApiError
from .models import ReplenishmentApproval, ReplenishmentGroupDelivery, ReplenishmentSubmission
from .replenishment_submit import compact_plan_lines, names


GROUP_WORDS = ("group_sent", "group_missing")
WORDS = ("continue", "declared", "not_launched", "rebuild", *GROUP_WORDS, *review.WORDS)
STEPS = ("declare_launched", "relaunch", "rebuild", "resend_group", *review.STEPS)
_RECENT = timedelta(days=7)
_SETTLED = "群消息刚处理过，不用再确认"
_ALREADY_OUT = "发送记录显示那条群消息已经发出去了，没有重发。请再看一下群里，做完在这里告诉你。"
_NOT_LAUNCHED = ("preparing", "waiting_click", "failed")


def _numbers(approvals) -> str:
    return "、".join(number for number in (run.main_no(approval) for approval in approvals) if number)


def status_text(source_key: str) -> dict[str, object]:
    """同一个确认码又回了一次时说的话。只读。"""
    submission = ReplenishmentSubmission.objects.filter(source_key=source_key).first()
    if submission is None:
        return {"found": False, "status": "", "text": ""}
    approvals = run.approvals_of(submission.id)
    if submission.status == "completed":
        text = f"这次备货已经提交过，没有再发起，也没有再发群。\n审批：{_numbers(approvals)}。"
        delivery = (ReplenishmentGroupDelivery.objects.filter(id=submission.group_delivery_id).first()
                    if submission.group_delivery_id else None)
        if delivery and delivery.delivered_at:
            text += f"群消息：{delivery.delivered_at.astimezone(run.SHANGHAI):%m-%d %H:%M} 已发。"
        elif submission.group_status == "skipped":
            text += "群消息：这些计划之前单独发过，这次没有再发。"
    elif submission.status in {"stopped", "uncertain"}:
        text = f"这次备货还没做完：{submission.error}"
    else:
        text = "这次备货正在做，做完在这里告诉你。"
    return {"found": True, "status": submission.status, "text": text}


def _latest(actor_email: str, *statuses: str) -> ReplenishmentSubmission | None:
    return (ReplenishmentSubmission.objects.filter(
        confirmed_by=actor_email, status__in=statuses, updated_at__gte=timezone.now() - _RECENT,
    ).order_by("-updated_at").first())


def _answer(text: str, step: str = "", approval_id: int = 0) -> dict[str, object]:
    return {"handled": True, "text": text,
            "followup": {"step": step, "approvalId": approval_id} if step else None}


_IGNORED = {"handled": False, "text": "", "followup": None}


def reply(
    word: str, actor_email: str, *, engine: run.Engine | None = None, number: str = "",
) -> dict[str, object]:
    """``handled`` 为假表示没有等着的事，这句话按普通聊天处理。"""
    engine = engine or run.Engine()
    if word in review.WORDS:
        return review.reply(word, number, actor_email, engine=engine)
    if word == "continue":
        return _continue(actor_email, engine, number)
    if word == "rebuild":
        return _rebuild_asked(actor_email, engine)
    if word in GROUP_WORDS:
        return _group_answered(word, number, actor_email, engine)
    if word not in {"declared", "not_launched"}:
        raise InventoryApiError("备货回话无效")
    unsure = [
        (submission, item) for submission in ReplenishmentSubmission.objects.filter(
            confirmed_by=actor_email, status="uncertain", updated_at__gte=timezone.now() - _RECENT,
        ).order_by("-updated_at")
        for item in run.approvals_of(submission.id) if item.status == "uncertain"
        and (not number or run.main_no(item) == number)
    ]
    if not unsure:
        return _answer(f"{number} 没有要确认发起的。") if number else dict(_IGNORED)
    said = "已经发起了" if word == "declared" else "没有发起"
    if not number and len(unsure) > 1:
        listed = "、".join(run.main_no(item) for _submission, item in unsure)
        return _answer(f"有 {len(unsure)} 张要确认：{listed}。回复“{said} {run.main_no(unsure[0][1])}”这样指明哪一张。")
    submission, approval = unsure[0]
    number = run.main_no(approval)
    if run.awaiting_answer(approval):
        return (_said_launched if word == "declared" else _said_not_launched)(submission, approval, actor_email, engine)
    if word == "declared":
        if run.declare_launched(approval.id, actor_email, engine=engine) == "launched":
            return _answer(f"表里已经有{number} 的审批单了，我接着往下做，做完告诉你。")
        return _answer("表里还没有链接。要按“已发起”处理，只补发群消息吗？", "declare_launched", approval.id)
    if run.check_not_launched(approval.id, engine=engine) == "launched":
        return _answer(f"表里已经有{number} 的审批单了，没有重发，我接着往下做。")
    return _answer(f"我又读了一遍，{number} 这一行还没有审批链接。要重新发起，请看下面这份确认。", "relaunch", approval.id)


def _changed_since(approval, engine: run.Engine) -> bool:
    """出图之后计划或备货表变过没有。"""
    try:
        engine._verify(approval, run.items_of(approval))
    except InventoryApiError as error:
        if error.status != 409:
            raise
        return True
    return False


def _said_launched(submission, approval, actor_email: str, engine: run.Engine) -> dict[str, object]:
    """本人点的那张：说发起了就接着等链接，不再叫人点。"""
    number = run.main_no(approval)
    if run.declare_launched(approval.id, actor_email, engine=engine) == "launched":
        approval.refresh_from_db()
        if wrong := run._not_as_submitted(approval):
            return _answer(f"表里已经有{number} 的审批单了。{wrong}")
        return _answer(f"表里已经有{number} 的审批单了，我接着往下做，做完告诉你。")
    approval.refresh_from_db()
    since = approval.progress.get("saidLaunched")
    if since and engine.now() - datetime.fromisoformat(since) >= run.CLICK_WAIT:
        return _answer("表里还是没有链接。还想接着等就不用管；要按“已发起”处理、只补发群消息，请看下面这份确认。",
                       "declare_launched", approval.id)
    if not since:
        engine._progress(approval, saidLaunched=engine.now().isoformat())
    text = f"好的，我接着等链接，回来了就自动往下做。{number} 不要再点按钮。"
    wrong, bad, expected = run._wrong_main_quantity(approval)
    if wrong:
        shown = "没有备货数量" if bad is None else f"曾经是 {bad:g} 件"
        text += f"这期间表里主行{shown}，审批单可能不是 {expected:g} 件：请先在钉钉撤销那张审批，链接回来后我告诉你怎么重做。"
    elif _changed_since(approval, engine):
        text += "这期间计划或数量变过：请先在钉钉撤销那张审批，链接回来后我告诉你怎么重做。"
    return _answer(text)


def _said_not_launched(submission, approval, actor_email: str, engine: run.Engine) -> dict[str, object]:
    """本人点的那张：说没发起，先再读一遍链接，仍没有才重做。"""
    number = run.main_no(approval)
    if run.check_not_launched(approval.id, engine=engine) == "launched":
        approval.refresh_from_db()
        if wrong := run._not_as_submitted(approval):
            return _answer(f"表里已经有{number} 的审批单了，没有重发。{wrong}")
        return _answer(f"表里已经有{number} 的审批单了，没有重发，我接着往下做。")
    items = run.items_of(approval)
    plans = run._plans_of(items)
    open_count = sum(plan.status == "confirmed" for plan in plans)
    others = [item for item in run.approvals_of(submission.id)
              if item.id != approval.id and item.status == "uncertain"]
    tail = f"另外还有 {_numbers(others)} 要确认。" if others else ""
    remind = "如果其实已经点过，会多出一张审批，请先到钉钉“我发起的”确认。"

    def settle(status: str, error: str) -> None:
        detail = {key: value for key, value in submission.detail.items() if key != "waitingSince"}
        run._save(submission, status="uncertain" if others else status,
                  error=others[0].error if others else error, detail=detail)

    if not open_count:
        if items and items[0].record_id:
            try:
                state = engine.table.approval_state(items[0].record_id)
            except InventoryApiError:
                state = ("", "")
            if state[1]:
                engine._launched(approval, state)
                settle("running", "")
                return _answer(f"表里刚刚出现了{number} 的审批单，里面计划都取消或完成了。请先在钉钉撤销这张审批，群消息没发。")
        engine._set(approval, status="preparing", error="", progress={
            key: value for key, value in approval.progress.items()
            if key not in {"askedClick", "saidLaunched", "sawOtherQuantity"}})
        run.void(approval.id)
        settle("stopped", "")
        closed = engine.retire(submission.id)
        if closed:  # 这里就说了，不再另发一遍
            submission.refresh_from_db()
            run.acknowledge(submission.id, submission.detail["notice"]["seq"])
        ending = "这次备货收掉了，群消息没发。" if closed else "这张不再做。"
        return _answer(f"好的，{number} 没有发起。里面的计划都取消或完成了，{ending}{tail}")
    engine._set(approval, status="preparing", error="", progress={
        key: value for key, value in approval.progress.items()
        if key not in {"askedClick", "saidLaunched", "sawOtherQuantity"}})
    if open_count < len(plans):
        engine._hold(approval)
        settle("stopped", f"{number} 里有计划取消或完成了。回复“重新出图”按剩下的计划重做")
        return _answer(
            f"{number} 里有 {len(plans) - open_count} 条已经取消或完成。"
            f"要按剩下的 {open_count} 条重做，请看下面这份确认。{tail}", "rebuild", approval.id)
    try:
        engine._verify(approval, items)
    except run.DataChanged as error:
        engine._hold(approval)
        if error.restore:
            how = f"{error.restore}，再回复“继续”；要换数量，请取消后重新下指令"
            settle("stopped", f"{number} 的备货表被改过。{how}")
            return _answer(f"好的，{number} 没有发起。备货表被改过，{how}。（{remind.rstrip('。')}）{tail}")
        settle("stopped", f"{number} 的数和图对不上了。回复“重新出图”按现在的数量重做")
        return _answer(f"{number} 的数和图对不上了。要重新出图，请看下面这份确认。{tail}", "rebuild", approval.id)
    if not approval.progress.get("marked") and items and items[0].record_id:
        mark = run._wait_mark(len(items))
        try:
            engine._schema()
            engine.table.mark(items[0].record_id, mark, previous=(mark, run.HOLD_MARK))
        except InventoryApiError:
            settle("running", "")
            return _answer(f"好的，没有发起。我先把 {number} 那一行标成“待发起”，标好后再叫你点。{remind}{tail}")
        approval.progress = {**approval.progress, "marked": True}
    engine._set(approval, status="waiting_click", progress={**approval.progress, "askedClick": True})
    settle("running", "")
    return _answer(
        f"好的，没有发起。请在备货表里点“备货流程发起”：{number} 那一行，点完会自动接着做。"
        f"（{remind.rstrip('。')}）{tail}")


def _continue(actor_email: str, engine: run.Engine, number: str = "") -> dict[str, object]:
    def held() -> list:
        return list(ReplenishmentSubmission.objects.filter(
            confirmed_by=actor_email, status="stopped", updated_at__gte=timezone.now() - _RECENT,
        ).order_by("created_at")[:20])

    before = held()
    closed = [submission for submission in before if engine.retire(submission.id)]
    stopped = held() if closed else before
    if number:  # 备货编号；还没排到编号的用下单时刻
        stopped = [submission for submission in stopped if number in _names_of(submission)]
        if not stopped:
            return _answer(f"没有停着的{number}。")
    if len(stopped) > 1:
        lines = [f"有 {len(stopped)} 次备货停着："]
        for submission in stopped:
            label, reason = _names_of(submission)[0], submission.error
            lines.append(f"· {reason[:60]}" if reason.startswith(label) else f"· {label}：{reason[:60]}")
        lines.append(f"回复“继续 {_names_of(stopped[0])[0]}”这样指明接着做哪一次。")
        return _answer("\n".join(lines))
    if stopped:
        run.resume(stopped[0].id, actor_email)
        return _answer(f"好的，{_names_of(stopped[0])[0]}从没做完的地方接着做，做完在这里告诉你。")
    if closed:
        return _answer("那次备货的计划都取消或完成了，已经收掉，没有要接着做的。")
    if (unclear := _latest(actor_email, "uncertain")) is not None:
        if unclear.group_status == "uncertain":
            return _answer("群消息不确定有没有发出。请先看群里：有就回“群里有了”，没有就回“群里没有”。")
        return _answer("结果还不确定，要先核对：发起了就回“已经发起了”，没有就回“没有发起”。")
    if _latest(actor_email, "waiting_click") is not None:
        return _answer("还在等你在备货表点“备货流程发起”。我每分钟看一次，点完会自动往下做。")
    if _latest(actor_email, "running") is not None:
        return _answer("正在做，做完在这里告诉你。")
    return dict(_IGNORED)


def _group_answered(word: str, number: str, actor_email: str, engine: run.Engine) -> dict[str, object]:
    waiting = [
        (submission, run.approvals_of(submission.id))
        for submission in ReplenishmentSubmission.objects.filter(
            confirmed_by=actor_email, status="uncertain", group_status="uncertain").order_by("created_at")[:50]
    ]
    if number:
        waiting = [(submission, approvals) for submission, approvals in waiting
                   if number in {run.main_no(approval) for approval in approvals}]
        if not waiting:
            return _answer(f"{number} 没有要核对群消息的。")
    if not waiting:
        return dict(_IGNORED)
    if len(waiting) > 1:
        listed = "、".join(_numbers(approvals) for _submission, approvals in waiting)
        said = "群里有了" if word == "group_sent" else "群里没有"
        first = run.main_no(waiting[0][1][0])
        return _answer(f"有 {len(waiting)} 次备货的群消息不确定：{listed}。回复“{said} {first}”这样指明哪一次。")
    submission, approvals = waiting[0]
    if word == "group_sent":
        run.confirm_group_sent(submission.id)
        return _answer("好的，按群里已经有了记下，不再发。做完在这里告诉你。")
    if run.settle_if_delivered(submission):
        return _answer(_ALREADY_OUT)
    since = submission.detail.get("groupUnknownAt")
    if since and engine.now() - datetime.fromisoformat(since) < run.GROUP_MISSING_WAIT:
        return _answer("刚提示不确定群里有没有发出，请再等一分钟看一下群里，再回复“群里没有”。")
    if rejected := _rejected_now(approvals, engine):
        because = (f"{_numbers(rejected)} 的审批已驳回或撤销，群消息没有补发。"
                   f"回复“重新提交 {run.main_no(rejected[0])}”或“取消 {run.main_no(rejected[0])} 的计划”")
        if len(rejected) < len(approvals):
            because += "，处理完回复“继续”发剩下的"
        run.record_group_missing(submission.id, stop_because=because)
        return _answer(f"记下了：群里没有。{because}。")
    return _answer("记下了：群里没有。要补发，请看下面这份确认。", "resend_group", approvals[0].id)


def _rejected_now(approvals, engine: run.Engine) -> list:
    """这会儿读一遍：哪几张审批已经驳回或撤销。"""
    records = {run.items_of(approval)[0].record_id: approval for approval in approvals}
    states = engine.table.approval_states(list(records))
    return [approval for record_id, approval in records.items()
            if states[record_id][0] in engine.table.config.rejected]


def _resend_target(approval_id: int, actor_email: str) -> ReplenishmentSubmission:
    approval = ReplenishmentApproval.objects.filter(id=approval_id).first()
    submission = approval and ReplenishmentSubmission.objects.filter(
        id=approval.submission_id, confirmed_by=actor_email).first()
    if not submission:
        raise InventoryApiError("这张审批不存在", code="not_found", status=404)
    if submission.status != "uncertain" or submission.group_status != "uncertain":
        raise InventoryApiError("这次备货的群消息刚被处理过，没有执行", code="conflict", status=409)
    return submission


def _names_of(submission) -> list[str]:
    """认这次备货的叫法：备货编号；还没排到编号的用下单时刻，同一分钟里下过几次的再加序号。"""
    numbers = [run.main_no(approval) for approval in run.approvals_of(submission.id)]
    if named := [number for number in numbers if number]:
        return named
    clock = f"{submission.created_at.astimezone(run.SHANGHAI):%H:%M}"
    start = submission.created_at.replace(second=0, microsecond=0)
    same = list(ReplenishmentSubmission.objects.filter(  # 做完的也数上，叫法才不会变
        confirmed_by=submission.confirmed_by, created_at__gte=start, created_at__lt=start + timedelta(minutes=1),
    ).order_by("created_at", "id").values_list("id", flat=True))
    return [f"{clock}-{same.index(submission.id) + 1}", clock] if len(same) > 1 else [clock]


def _ask_first(submission, approval, engine: run.Engine) -> dict[str, object]:
    """叫过人点、还没看到链接：先问清楚发起没有，再谈重新出图。"""
    number = run.main_no(approval)
    engine.ask_whether_launched(submission, f"{number} 要重新出图")
    submission.refresh_from_db()
    if submission.status != "uncertain":
        return _answer(f"{number} 已经有审批单了，不能重新出图，我接着往下做。")
    return _answer(submission.error)


def _rebuild_asked(actor_email: str, engine: run.Engine) -> dict[str, object]:
    submission = _latest(actor_email, "stopped") or _latest(actor_email, "waiting_click")
    if submission is None:
        unsure = _latest(actor_email, "uncertain")
        asking = [item for item in run.approvals_of(unsure.id) if run.awaiting_answer(item)] if unsure else []
        return _answer(f"先确认发起了没有。{run.question(_numbers(asking))}") if asking else dict(_IGNORED)
    found = False
    for approval in run.approvals_of(submission.id):
        if approval.status not in run.NOT_LAUNCHED:
            continue
        items = run.items_of(approval)
        plans = run._plans_of(items)
        open_count = sum(plan.status == "confirmed" for plan in plans)
        number = run.main_no(approval) or "这张审批"
        if open_count and open_count < len(plans):
            if run.maybe_clicked(approval):
                return _ask_first(submission, approval, engine)
            return _answer(
                f"{number} 里有 {len(plans) - open_count} 条已经取消或完成。"
                f"要按剩下的 {open_count} 条重做，请看下面这份确认。", "rebuild", approval.id)
        if not open_count or not approval.snapshot:
            continue
        found = True
        try:
            engine._verify(approval, items)
        except InventoryApiError as error:
            if error.status != 409:
                raise
            if run.maybe_clicked(approval):
                return _ask_first(submission, approval, engine)
            if isinstance(error, run.DataChanged) and error.restore:  # 手工改的表，重新出图写不回去
                return _answer(f"{number} 的备货表被改过。{error.restore}，再回复“继续”；要换数量，请取消后重新下指令")
            return _answer(f"{number} 的数和图对不上了。要重新出图，请看下面这份确认。", "rebuild", approval.id)
    if not found:
        return dict(_IGNORED)
    how = "回复“继续”接着做" if submission.status == "stopped" else "在备货表点“备货流程发起”就行"
    return _answer(f"图和现在的数一致，不用重新出图。{how}。")


def _target(step: str, approval_id: int, actor_email: str) -> tuple[ReplenishmentApproval, list]:
    if step not in STEPS:
        raise InventoryApiError("备货回话无效")
    approval = ReplenishmentApproval.objects.filter(id=approval_id).first()
    submission = approval and ReplenishmentSubmission.objects.filter(
        id=approval.submission_id, confirmed_by=actor_email).first()
    if not submission:
        raise InventoryApiError("这张审批不存在", code="not_found", status=404)
    allowed = _NOT_LAUNCHED if step == "rebuild" else ("uncertain",)
    if approval.status not in allowed:
        raise InventoryApiError("这张审批刚被处理过，没有执行", code="conflict", status=409)
    return approval, run.items_of(approval)


def followup_preview(step: str, approval_id: int, actor_email: str, *, engine: run.Engine | None = None
                     ) -> dict[str, object]:
    """确认前要看的摘要。只读。"""
    engine = engine or run.Engine()
    if step in review.STEPS:
        return review.preview(step, approval_id, actor_email, engine=engine)
    if step == "resend_group":
        try:
            submission = _resend_target(approval_id, actor_email)
        except InventoryApiError as error:
            if error.status != 409:
                raise
            return {"lines": [_SETTLED], "closed": _SETTLED}  # 旧确认码不会再有用了
        delivery = ReplenishmentGroupDelivery.objects.filter(idempotency_key=run.group_key(submission)).first()
        header_lines = [
            f"影响：由「{APPROVED_ROBOT_NAME}」在「{APPROVED_GROUP_NAME}」补发备货群消息，"
            "只补发这一次，发出后系统收不回。",
            "注意：请先确认群里确实没有上次那条。",
        ]
        if not delivery:
            return {"lines": header_lines}
        msg_lines = delivery.message_text.split("\n")
        full_lines = [*header_lines, "内容：", *msg_lines]
        if len("\n".join(full_lines)) <= 1500:
            return {"lines": full_lines}
        non_empty = [line for line in msg_lines if line.strip()]
        tail_line = non_empty[-1] if non_empty else ""
        omit_line = f"  …（中间省略，共 {len(delivery.plan_ids)} 条计划，全文核验码 {delivery.message_sha256[:12]}）"
        fixed_len = len("\n".join([*header_lines, "内容：", omit_line, *([tail_line] if tail_line else [])]))
        head_budget = min(900, max(100, 1780 - fixed_len))
        kept_head: list[str] = []
        used = 0
        body_source = msg_lines[:-1] if tail_line else msg_lines
        for line in body_source:
            add = len(line) + (1 if kept_head else 0)
            if used + add > head_budget:
                if not kept_head and head_budget > 20:
                    kept_head.append(line[:head_budget - 1] + "…")
                break
            kept_head.append(line)
            used += add
        result_lines = [*header_lines, "内容：", *kept_head, omit_line]
        if tail_line and (not kept_head or kept_head[-1] != tail_line):
            result_lines.append(tail_line)
        if len("\n".join(result_lines)) > 1800 and tail_line:
            excess = len("\n".join(result_lines)) - 1800
            result_lines[-1] = tail_line[:max(0, len(tail_line) - excess - 1)] + "…"
        return {"lines": result_lines}
    approval, items = _target(step, approval_id, actor_email)
    number = run.main_no(approval)
    if step == "rebuild" and run.maybe_clicked(approval):
        raise InventoryApiError(run.question(number), code="conflict", status=409)
    if items[0].record_id and engine.table.approval_state(items[0].record_id)[1]:
        hint = "回复“已经发起了”接着做" if approval.status == "uncertain" else "不能重新出图"
        raise InventoryApiError(f"{number} 这一行已经有审批单了，{hint}", code="conflict", status=409)
    plans = run._plans_of(items)
    dropped = 0
    if step == "rebuild":  # 取消或完成了的不再提交
        dropped = len(plans)
        plans = [plan for plan in plans if plan.status == "confirmed"]
        dropped -= len(plans)
        if not plans:
            raise InventoryApiError("里面没有还在途的计划了", code="conflict", status=409)
    size = f"{len(plans)} 个货品，{sum(plan.planned_quantity for plan in plans)} 件"
    buyers = list(dict.fromkeys(name for plan in plans for name in names(plan.buyer)))
    group = (f"发群消息：1 条，由「{APPROVED_ROBOT_NAME}」发到「{APPROVED_GROUP_NAME}」，"
             f"{'、'.join('@' + name for name in buyers)}")
    entries = [(plan.product_code, plan.planned_quantity, "") for plan in plans]
    digest_hex = hashlib.sha256(
        json.dumps(
            [(plan.id, plan.product_code, int(plan.planned_quantity)) for plan in plans],
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    if step == "declare_launched":
        lines = [f"影响：按“已发起”处理{number}，只补发群消息，不会再发起审批。群消息发出后系统收不回。",
                 f"{number}：{size}", group]
    elif step == "relaunch":
        fixed_head = [
            f"影响：重新发起{number} 的审批（{size}），发起后系统收不回。",
            "注意：如果其实已经点过，会多出一张审批，请先到钉钉“审批 → 我发起的”里确认没有这张单。",
        ]
        budget = max(200, 1720 - sum(len(line) + 1 for line in (*fixed_head, group)))
        rows = compact_plan_lines(entries, budget=budget, digest_hex=digest_hex)
        lines = [*fixed_head, *rows, group]
    else:
        fixed_head = [
            f"影响：按现在的数量重新出图、重新走一遍{number}（{size}）。审批和群消息发出后系统收不回。",
            "注意：如果其实已经点过，会多出一张审批，请先到钉钉“我发起的”确认。",
            *([f"注意：已经取消或完成的 {dropped} 条不再提交。"] if dropped else []),
        ]
        budget = max(200, 1720 - sum(len(line) + 1 for line in (*fixed_head, group)))
        rows = compact_plan_lines(entries, budget=budget, digest_hex=digest_hex)
        lines = [*fixed_head, *rows, group]
    return {"lines": lines}


def followup_run(
    step: str, approval_id: int, actor_email: str, *, engine: run.Engine | None = None,
    source_key: str = "", principal: Principal | None = None,
) -> dict[str, object]:
    engine = engine or run.Engine()
    if step in review.STEPS:
        return review.execute(step, approval_id, actor_email, engine=engine, source_key=source_key,
                              principal=principal)
    if step == "resend_group":
        submission = _resend_target(approval_id, actor_email)
        if run.settle_if_delivered(submission):
            return {"text": _ALREADY_OUT}
        run.record_group_missing(submission.id)
        return {"text": "已开始补发，发出后告诉你。"}
    approval, _items = _target(step, approval_id, actor_email)
    if step == "declare_launched":
        run.confirm_declared(approval.id, actor_email)
        text = "已按“已发起”处理，不会再发起审批。群消息发出后告诉你。"
    elif step == "relaunch":
        run.relaunch(approval.id, actor_email)
        text = "已开始重新发起，做完在这里告诉你。"
    else:
        run.rebuild(approval.id, actor_email, engine=engine)
        text = "已开始重新出图，做完在这里告诉你。"
    return {"text": text}
