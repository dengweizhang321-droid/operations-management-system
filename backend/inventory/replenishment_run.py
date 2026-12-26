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
from .dingtalk_sync import DingTalkReplenishmentGateway, load_target, sync_replenishment_plan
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
from .replenishment_submit import MAX_ROWS, DingTalkDirectory, check_rows, group_rows, names
from .replenishment_table import ApprovalTable, FlowRejected, RowChanged, switches
from .revisions import bump_revision
from .write_requests import lock_active_authority


SHANGHAI = ZoneInfo("Asia/Shanghai")
LEASE = timedelta(minutes=10)  # 比最慢的一步长得多
LINK_WAIT = timedelta(minutes=2)  # 发起后等审批链接
CLICK_WAIT = timedelta(minutes=30)  # 等人点按钮
MORE, WAIT, DONE = "more", "wait", "done"
LAUNCHING_MARK = "系统发起中，不要点"
GROUP_UNKNOWN = "审批已发起，群消息不确定有没有发出，没有重发。请先看群里有没有"
logger = logging.getLogger(__name__)


def _wait_mark(count: int) -> str:
    return f"待发起：点这一行（共 {count} 个货品）" if count > 1 else "待发起：点这一行"


def _follower_mark(main_no: str) -> str:
    return f"随 {main_no} 一起提交，不用点"


def _followed_mark(main_no: str) -> str:
    return f"已随 {main_no} 一起提交"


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


def _duplicate(digest: str, source_key: str = "") -> str:
    """同样的内容是不是已经提交过。那批计划全取消了就不算。"""
    earlier = ReplenishmentSubmission.objects.filter(content_sha256=digest).exclude(status="cancelled")
    for previous in earlier.exclude(source_key=source_key).order_by("-created_at")[:20]:
        approvals = approvals_of(previous.id)
        plan_ids = [item.plan_id for approval in approvals for item in items_of(approval)]
        if not ReplenishmentPlanItem.objects.filter(id__in=plan_ids).exclude(status="cancelled").exists():
            continue
        when = previous.created_at.astimezone(SHANGHAI).strftime("%m-%d %H:%M")
        numbers = "、".join(main_no(approval) for approval in approvals if main_no(approval))
        return f"同样的内容 {when} " + (f"已经随 {numbers} 提交过" if numbers else "已经提交过")
    return ""


def examine(payloads: list[dict], *, confirmer_user_id: str = "", source_key: str = "") -> dict[str, object]:
    """提交前把会发生什么、为什么不能提交一次说清。只读：不建计划，不写钉钉。"""
    _require_enabled()
    table = approval_table()
    table.verify_schema()
    directory = DingTalkDirectory(table.gateway)
    rows = [{**payload, "id": str(index)} for index, payload in enumerate(payloads)]
    problems = check_rows(rows, directory)
    digest = content_digest(rows)
    if not problems and (repeated := _duplicate(digest, source_key)):
        problems = [repeated]
    groups = group_rows(rows) if rows else []
    system_operators = (
        set() if problems else _system_operators(
            groups, switches()["systemLaunch"], confirmer_user_id, resolve=directory.user))
    return {
        "ok": not problems,
        "problems": problems,
        "contentSha256": digest,
        "totalQuantity": sum(int(row["plannedQuantity"]) for row in rows),
        "rows": [
            {key: row.get(key) for key in (
                "productCode", "productName", "supplier", "warehouse", "buyer", "operatorName", "plannedQuantity",
                "department", "planType", "orderDate", "requiresInspection", "notes")}
            for row in rows
        ],
        "approvals": [
            {
                "buyer": group.buyer, "operator": group.operator, "warehouse": group.warehouse,
                "supplier": group.supplier, "department": group.department,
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
    confirmer_name: str = "", confirmer_user_id: str = "",
) -> dict[str, object]:
    """确认之后：建计划并登记这次备货，一起成功或一起不建。同一个来源只建一次。"""
    _require_enabled()
    existing = ReplenishmentSubmission.objects.filter(source_key=source_key).first()
    if existing is not None:
        return _submitted(existing)
    facts = examine(payloads, confirmer_user_id=confirmer_user_id, source_key=source_key)
    if facts["contentSha256"] != content_sha256:
        raise InventoryApiError("内容变了，没有建计划，请重新下指令", code="conflict", status=409)
    if facts["problems"]:
        raise InventoryApiError("不能提交：" + "；".join(facts["problems"]), code="conflict", status=409)
    operators = {item["operator"] for item in facts["approvals"] if item["mode"] == "system"}
    with _write():  # 写入串行：同时确认两次，第二次在这里看到第一次建好的
        existing = ReplenishmentSubmission.objects.filter(source_key=source_key).first()
        if existing is None:
            if repeated := _duplicate(content_sha256, source_key):
                raise InventoryApiError(repeated, code="conflict", status=409)
            plans = import_plans(payloads, actor_email, content_sha256, source_batch_id)
            bound = load_target().profile.split(":", 1)[1] if operators else ""
            existing = create_submission(
                source_key, actor_email, [plan.id for plan in plans], confirmer_name=confirmer_name,
                confirmer_user_id=confirmer_user_id, system_launch=bool(operators), bound_user_id=bound or None,
                # 钉钉上查过的结果直接用，事务里不再发请求。
                operator_user_id=lambda name: bound if name in operators else "")
    return _submitted(existing)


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
    rows = [plan_payload(plan) for plan in plans]
    groups = group_rows(rows)

    system_launch = switches()["systemLaunch"] if system_launch is None else system_launch
    system_operators = _system_operators(
        groups, system_launch, confirmer_user_id, bound_user_id, operator_user_id)

    try:
        with _write():
            if ReplenishmentApprovalItem.objects.filter(plan_id__in=plan_ids, active=True).exists():
                raise InventoryApiError("有计划已经随别的审批提交，没有重复提交", code="conflict", status=409)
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


def _comparable(rows: list[dict]) -> dict[str, dict]:
    return {
        row["planId"]: {
            **{key: value for key, value in row.items() if key not in {"approvalStatus", "approvalUrl"}},
            "notes": image.clean_notes(row.get("notes")),
        }
        for row in rows
    }


def _with_notice(detail: dict, kind: str, text: str) -> dict:
    """要回给确认人的一句话。序号往上加，确认收到后记下序号，同一句不发第二次。"""
    previous = detail.get("notice") or {}
    seq = int(previous.get("seq", 0)) + 1
    if previous and previous["seq"] > detail.get("noticedSeq", 0):  # 上一句还没送到，接在前面
        text = f"{previous['text']}\n\n{text}"
    return {**detail, "notice": {"seq": seq, "kind": kind, "text": text[:2000]}}


def _completed_text(submission, approvals) -> str:
    numbers = "、".join(main_no(approval) for approval in approvals)
    group = ("群消息已发" if submission.group_status == "sent"
             else "这些计划之前单独发过备货群，这次没有再发群消息")
    unmarked = [code for approval in approvals for code in approval.progress.get("unmarked", [])]
    tail = f"。这几行没有标上审批链接：{'、'.join(unmarked)}" if unmarked else ""
    return f"{numbers} 的审批已发起，{group}{tail}"


def pending_notices(now: datetime) -> list[dict[str, object]]:
    found = []
    recent = ReplenishmentSubmission.objects.filter(
        status__in=["stopped", "uncertain", "completed"], updated_at__gte=now - timedelta(days=7)
    ).order_by("updated_at")
    for submission in recent.iterator(chunk_size=100):
        notice = submission.detail.get("notice")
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

    def drive(self, submission_id: str, *, seconds: float | None = None, limit: int = 200) -> str:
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
        try:
            result = self._step(submission)
        except InventoryApiError as error:
            result = self._stop(submission, str(error))
        except Exception:
            logger.exception("replenishment_submission_step_failed")
            result = self._stop(submission, "执行出错，回复“继续”再试一次")
        with _write():
            ReplenishmentSubmission.objects.filter(id=submission_id, lease_owner=self.owner).update(
                lease_owner="", lease_until=None)
        return result

    def _stop(self, submission, message: str, *, status: str = "stopped") -> str:
        _save(submission, status=status, error=message[:500],
              detail=_with_notice(submission.detail, status, message))
        return DONE

    def _step(self, submission) -> str:
        approvals = approvals_of(submission.id)
        items = {approval.id: items_of(approval) for approval in approvals}

        if not all(approval.status in {"waiting_click", "launching"} for approval in approvals):
            self._schema()

        # 重新提交的：先把这几行上一次的审批状态、链接和图清掉。
        clear = submission.detail.get("clear") or []
        if clear:
            _save(submission, step="clear")
            self.table.clear_approval(clear[0]["recordId"], clear[0]["url"], clear[0]["files"])
            _save(submission, detail={**submission.detail, "clear": clear[1:]})
            return MORE

        # 1. 全部行写进备货表；有一行不成就全部停。
        synced = list(submission.detail.get("synced", []))
        for approval in approvals:
            for item in items[approval.id]:
                if item.plan_id in synced:
                    continue
                submission.step = "sync"
                try:
                    sync_replenishment_plan(item.plan_id, submission.confirmed_by, gateway=self.table.gateway)
                except InventoryApiError as error:
                    plan = ReplenishmentPlanItem.objects.filter(id=item.plan_id).first()
                    raise InventoryApiError(
                        f"{plan.product_code if plan else item.plan_id} 没能写进备货表：{error}",
                        code=error.code, status=error.status) from error
                _save(submission, step="sync", detail={**submission.detail, "synced": [*synced, item.plan_id]})
                return MORE

        # 2. 从表里读回来定主行、存数据；两个及以上货品时主行备注加一句。
        for approval in approvals:
            if not approval.snapshot:
                self._settle(approval, items[approval.id])
                return MORE
            if len(items[approval.id]) > 1 and not approval.progress.get("noted"):
                sync_replenishment_plan(approval.main_plan_id, submission.confirmed_by, gateway=self.table.gateway)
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
                _save(submission, step="image")
                self._images(approval, items[approval.id])
                return MORE
            if not approval.progress.get("marked"):
                _save(submission, step="mark")
                self._mark(approval, items[approval.id])
                return MORE

        # 6. 已经发起的，给其他行写标记和链接。
        for approval in approvals:
            if approval.status == "launched" and not approval.progress.get("followers"):
                _save(submission, step="follow")
                self._followers(approval, items[approval.id])
                return MORE

        # 5. 发起前再核对一遍；系统发起的逐张来，本人点的全部备好再一起等。
        for approval in approvals:
            if approval.status != "preparing":
                continue
            state = self.table.approval_state(items[approval.id][0].record_id)
            asked = approval.mode == "click"  # 本人点的：标记写上以后，点了就算数
            expected = _wait_mark(len(items[approval.id])) if asked else LAUNCHING_MARK
            if state[1]:
                if asked:
                    self._launched(approval, state)
                else:
                    self._clicked_early(approval)
                return MORE
            if state[0] != expected:
                raise InventoryApiError(
                    f"{main_no(approval)} 这一行的审批状态是“{state[0]}”，没有发起审批", code="conflict", status=409)
            self._verify(approval, items[approval.id])
            if approval.mode == "click":
                self._set(approval, status="waiting_click")
                detail = dict(submission.detail)
                detail.setdefault("waitingSince", self.now().isoformat())
                _save(submission, step="click", detail=detail)
                return MORE
            return self._launch(submission, approval, items[approval.id])

        waiting = [approval for approval in approvals if approval.status == "waiting_click"]
        if waiting:
            return self._check_clicks(submission, waiting, items)

        # 7. 全部确认发起了才发群，整次只发一次。
        return self._send_group(submission, approvals, items)

    def _set(self, approval, **values) -> None:
        _save(approval, **values)

    def _progress(self, approval, **values) -> None:
        self._set(approval, progress={**approval.progress, **values})

    def _settle(self, approval, items) -> None:
        plans = _plans_of(items)
        rows = self.table.read_rows(plans)
        main = next(plan for plan in plans if plan.id == rows[0]["planId"])
        snapshot = {
            "mainNo": rows[0]["no"],
            "common": {
                "buyer": main.buyer, "operator": main.operator_name, "supplier": main.supplier,
                "warehouse": main.warehouse, "department": main.department,
                "inspection": "是" if main.requires_inspection else "否",
            },
            "rows": rows,
        }
        digest = hashlib.sha256(
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        by_plan = {item.plan_id: item for item in items}
        with _write():
            for position, row in enumerate(rows, start=1):
                item = by_plan[row["planId"]]
                item.position, item.record_id, item.record_no = position, row["recordId"], row["no"][:64]
                item.save(update_fields=["position", "record_id", "record_no"])
            approval.snapshot, approval.snapshot_sha256, approval.main_plan_id = snapshot, digest, main.id
            approval.save(update_fields=["snapshot", "snapshot_sha256", "main_plan_id", "updated_at"])

    def _page_names(self, approval) -> list[str]:
        return [page.file_name for page in image.pages(approval.snapshot, "")]

    def _images(self, approval, items) -> None:
        names_ = self._page_names(approval)
        replaced = ReplenishmentApproval.objects.filter(id=approval.replaces_id).first()
        replaceable = self._page_names(replaced) if replaced and replaced.snapshot else []
        if names_ and (replaceable or not self.table.attached(items[0].record_id, names_)):
            generated = self.now().astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M")
            options = {"renderer": self.renderer} if self.renderer else {}
            files = image.render(approval.snapshot, generated, **options)
            self._set(approval, image_sha256=[hashlib.sha256(content).hexdigest() for _, content in files])
            self.table.attach(items[0].record_id, files, replaceable=replaceable)
        self._progress(approval, images=True)

    def _mark(self, approval, items) -> None:
        number = main_no(approval)
        if self.table.approval_state(items[0].record_id)[1]:
            self._clicked_early(approval)
            return
        own = (_wait_mark(len(items)), LAUNCHING_MARK)
        self.table.mark(items[0].record_id, own[0] if approval.mode == "click" else LAUNCHING_MARK, previous=own)
        for item in items[1:]:
            self.table.mark(item.record_id, _follower_mark(number))
        self._progress(approval, marked=True)

    def _verify(self, approval, items) -> None:
        number = main_no(approval)
        plans = _plans_of(items)
        if any(plan.status != "confirmed" for plan in plans):
            raise InventoryApiError(f"{number} 里有计划已经取消或完成，没有发起审批", code="conflict", status=409)
        stopped = "刚被改过，图已不对，没有发起审批"
        try:
            rows = self.table.read_rows(plans)
        except RowChanged as error:
            raise InventoryApiError(
                f"备货表{stopped}。{error}。回复“重新出图”按现在的数量重做", code="conflict", status=409) from error
        before, after = _comparable(approval.snapshot["rows"]), _comparable(rows)
        changed = [before[key]["no"] for key in before if before[key] != after.get(key)]
        if changed:
            raise InventoryApiError(
                f"{'、'.join(changed)} {stopped}。回复“重新出图”按现在的数量重做", code="conflict", status=409)
        names_ = self._page_names(approval)
        if names_ and not self.table.attached(items[0].record_id, names_):
            raise InventoryApiError(f"{number} 的附图不在了，没有发起审批", code="conflict", status=409)

    def _clicked_early(self, approval) -> None:
        """还没轮到发起、主行却已经有审批单：可能有人点过。不覆盖、不重发，交给人核对。"""
        self._set(approval, status="uncertain", error=(
            f"{main_no(approval)} 这一行已经有审批单了，系统没有再发起，群消息还没发。"
            "请看一下这张单对不对，对的话回复“已经发起了”")[:500])

    def _launched(self, approval, state: tuple[str, str]) -> None:
        with _write():
            approval.status, approval.approval_status, approval.approval_url = "launched", state[0][:64], state[1][:1000]
            approval.launched_at, approval.error = self.now(), ""
            approval.save(update_fields=[
                "status", "approval_status", "approval_url", "launched_at", "error", "updated_at"])
            bump_revision({"kind": "replenishment_approval_launched", "approvalId": approval.id})

    def _launch(self, submission, approval, items) -> str:
        record_id, number = items[0].record_id, main_no(approval)
        _save(submission, step="launch")
        with _write():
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
            states = self.table.approval_states([items[approval.id][0].record_id for approval in waiting])
        except InventoryApiError:
            states = {}
        for approval in waiting:
            state = states.get(items[approval.id][0].record_id, ("", ""))
            if state[1]:
                self._launched(approval, state)
                return MORE
        if not submission.detail.get("waitingSince"):  # 刚回过“继续”，重新计时
            _save(submission, detail={**submission.detail, "waitingSince": self.now().isoformat()})
        since = datetime.fromisoformat(submission.detail["waitingSince"])
        if self.now() - since >= CLICK_WAIT:
            numbers = "、".join(main_no(approval) for approval in waiting)
            return self._stop(
                submission,
                f"{numbers} 还没发起审批，群消息也还没发。请在备货表点“备货流程发起”，点完回复“继续”")
        _save(submission, status="waiting_click")
        return WAIT

    def _followers(self, approval, items) -> None:
        number, unmarked = main_no(approval), []
        codes = {row["planId"]: row["productCode"] for row in approval.snapshot["rows"]}
        for item in items[1:]:
            try:
                self.table.mark(item.record_id, _followed_mark(number), url=approval.approval_url,
                                previous=(_follower_mark(number),))
            except InventoryApiError:
                unmarked.append(codes.get(item.plan_id, item.plan_id))
        self._progress(approval, followers=True, unmarked=unmarked)

    def _send_group(self, submission, approvals, items) -> str:
        if submission.group_status in {"sent", "skipped"}:
            _save(submission, status="completed", step="done", error="",
                  detail=_with_notice(submission.detail, "completed", _completed_text(submission, approvals)))
            return DONE
        if submission.group_status == "uncertain":
            return self._stop(submission, submission.error, status="uncertain")
        plan_ids = [item.plan_id for approval in approvals for item in items[approval.id]]
        key = group_key(submission)
        _save(submission, status="running", step="group")
        earlier = ReplenishmentGroupDelivery.objects.filter(idempotency_key=key).first()
        if earlier is not None:  # 上次发完还没记账就停了：以发送记录为准
            if earlier.status == "delivered":
                _save(submission, group_status="sent", group_delivery_id=str(earlier.id))
                return MORE
            _save(submission, group_status="uncertain")
            return self._stop(submission, GROUP_UNKNOWN, status="uncertain")
        wanted = set(plan_ids)
        already = ReplenishmentGroupDelivery.objects.exclude(idempotency_key=key).filter(
            status__in=["delivered", "sending", "uncertain"]).values_list("plan_ids", flat=True)
        replaces = submission.detail.get("replaces")
        if not replaces and any(wanted & set(ids or []) for ids in already.iterator(chunk_size=200)):
            _save(submission, group_status="skipped")
            return MORE
        footer = "审批：" + "、".join(
            f"{main_no(approval)}（{len(items[approval.id])} 个货品）" for approval in approvals
        ) + "，审批中，通过后再下单"
        try:
            preview = build_group_preview(
                plan_ids, APPROVED_GROUP_NAME, APPROVED_ROBOT_NAME, gateway=self.group, footer=footer,
                header="" if not replaces else "重新提交，以这条为准" + (
                    f"，代替 {replaces['groupAt']} 的消息" if replaces.get("groupAt") else ""))
            preview["previewToken"] = key
            delivered = _deliver_preview(preview, submission.confirmed_by, self.group)
        except Exception as error:
            reason = str(error) if isinstance(error, InventoryApiError) else "钉钉群消息发送出错"
            sent_maybe = ReplenishmentGroupDelivery.objects.filter(idempotency_key=key).exclude(
                status="delivered").exists()
            if sent_maybe:
                _save(submission, group_status="uncertain")
                return self._stop(submission, GROUP_UNKNOWN, status="uncertain")
            _save(submission, group_status="failed")
            return self._stop(submission, f"审批已发起，群消息没发成：{reason}。回复“继续”只补发群消息")
        _save(submission, group_status="sent", group_delivery_id=str(delivered["deliveryId"]))
        return MORE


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
        detail = {key: value for key, value in submission.detail.items() if key != "waitingSince"}
        submission.status, submission.error, submission.detail = "running", "", detail
        if submission.group_status == "failed":
            submission.group_status = ""
        submission.save(update_fields=["status", "error", "detail", "group_status", "updated_at"])
    return submission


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


def rebuild(approval_id: int, actor_email: str, *, engine: Engine) -> None:
    """数据改过、要重新出图：这一张作废留底，同样的计划重走一遍。要重新确认后才调用。

    只用于确定没发起过的：主行上已经有审批单就拒绝。
    """
    approval, submission = _approval(approval_id)
    if approval.status not in {"preparing", "waiting_click", "failed"}:
        raise InventoryApiError("这张审批现在不能重新出图", code="conflict", status=409)
    items = items_of(approval)
    if items[0].record_id and engine.table.approval_state(items[0].record_id)[1]:
        raise InventoryApiError(f"{main_no(approval)} 已经有审批单了，不能重新出图", code="conflict", status=409)
    plan_ids = [item.plan_id for item in items]
    with _write():
        taken = ReplenishmentApproval.objects.filter(
            id=approval.id, status__in=["preparing", "waiting_click", "failed"]
        ).update(status="voided", updated_at=timezone.now())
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
        detail["synced"] = [plan_id for plan_id in detail.get("synced", []) if plan_id not in plan_ids]
        submission.status, submission.error, submission.detail = "running", "", detail
        submission.save(update_fields=["status", "error", "detail", "updated_at"])
