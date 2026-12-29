"""“新建备货计划并提交审批”的钉钉那一半：写摘要、确认后交给库存服务、回话和通知。

建计划、写备货表、发起审批、发群都在库存写入服务里做，这里只通过内部接口调用。
只能在和机器人的私聊里下达和确认：结果、提醒都回到同一个私聊。
"""
from __future__ import annotations

from datetime import timedelta
import json
import logging
import math
import re
from zoneinfo import ZoneInfo

from django.utils import timezone

from inventory.replenishment_table import switches

from . import models as m
from .policy import AiError, digest, dingtalk_colleague_scope, mutation


SUBMIT = "submit_replenishment"
FOLLOWUP = "replenishment_followup"
ACTIONS = (SUBMIT, FOLLOWUP)
PATH = "/api/inventory/replenishment/submissions"
DEFAULT_WAREHOUSE = "广东仓"
DEFAULT_DEPARTMENT = "志高项目组"
DEFAULT_PLAN_TYPE = "常规备货"
SHANGHAI = ZoneInfo("Asia/Shanghai")
PRIVATE_ONLY = "备货提交审批只能在和志高助手的钉钉私聊里下达和确认"
REPLY_WORDS = {
    "继续": "continue", "已经发起了": "declared", "已发起": "declared",
    "没有发起": "not_launched", "没发起": "not_launched", "重新出图": "rebuild",
    "群里有了": "group_sent", "群里没有": "group_missing",
}
# 带备货编号的几句（比对时空格已经去掉）。
_COMMANDS = (
    (re.compile(r"继续(备货\d{1,12}|\d{2}:\d{2}(?:-\d{1,2})?)"), "continue"),
    (re.compile(r"继续(\d{2})：(\d{2}(?:-\d{1,2})?)"), "continue"),
    (re.compile(r"(?:已经发起了|已发起)(备货\d{1,12})"), "declared"),
    (re.compile(r"没(?:有)?发起(备货\d{1,12})"), "not_launched"),
    (re.compile(r"群里有了(备货\d{1,12})"), "group_sent"),
    (re.compile(r"群里没有(备货\d{1,12})"), "group_missing"),
    (re.compile(r"通知采购(备货\d{1,12})?"), "notify"),
    (re.compile(r"重新提交(备货\d{1,12})"), "resubmit"),
    (re.compile(r"取消(备货\d{1,12})的计划"), "cancel_plans"),
)
_SENTENCE_END = "。．.！!～~"
ROWS_PER_IMAGE = 15
_NOTICE_MARK = {"click": "👉 ", "completed": "📦 ", "stopped": "⚠️ ", "uncertain": "⚠️ ", "review": "⚠️ "}
# 每一项在全部行里都一样时只写一次。
_FIELDS = (
    ("buyer", "采购"), ("operatorName", "运营"), ("warehouse", "仓库"), ("department", "部门"),
    ("requiresInspection", "验货"), ("orderDate", "下单日期"), ("supplier", "供应商"), ("planType", "备货类型"),
    ("expectedArrivalDate", "预计到货日"), ("expectedConsumptionDays", "预计消耗天数"), ("notes", "备注"),
)
logger = logging.getLogger(__name__)


def _post(principal, payload: dict, *, timeout: int = 90, request_id: str | None = None) -> dict:
    from . import system_actions

    return system_actions._signed_request_json(
        "POST", system_actions._inventory_writer_base(), PATH, principal, payload=payload, request_id=request_id,
        timeout=timeout, error_code="replenishment_submission_failed", service_label="库存写入服务")


# -- 摘要 ------------------------------------------------------------------

def _bound_sender(principal) -> str:
    """出摘要时还拿不到发消息的人：账号只绑了一个钉钉用户时按它算。"""
    from . import action_drafts

    try:
        config = action_drafts._default_dingtalk_config_reader()()
        found = [item["senderId"] for item in config["bindings"] if item["ownerEmail"] == principal.email.lower()]
    except Exception:
        return ""
    return found[0] if len(found) == 1 else ""


def confirmer_for(row, principal, conversation_type: str, conversation_id: str) -> str:
    """确认这一步只认本人私聊；返回私聊里那个人的钉钉用户号。"""
    if row.source_channel != "dingtalk" or conversation_type != "1" or not conversation_id:
        raise AiError(f"{PRIVATE_ONLY}；这次没有执行", "access_denied", 403)
    _refuse_settled(json.loads(row.payload_json or "{}"), principal)
    sender = (m.AiDingTalkSession.objects
              .filter(conversation_type="1", external_conversation_id=conversation_id,
                      owner_email=principal.email.lower())
              .order_by("-created_at").values_list("sender_id", flat=True).first())
    return sender or ""


def _value(key: str, value) -> str:
    from .business_actions import _show

    if key == "requiresInspection":
        return "需验货" if value else "不验货"
    return _show(value)


def _shanghai_today() -> str:
    return timezone.now().astimezone(SHANGHAI).date().isoformat()


def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def prepare_submit_rows(
    payload: dict,
    *,
    default_order_date: str | None = None,
) -> tuple[list[dict], list[tuple[str, object]], list[int]]:
    """Validate submit_replenishment payload, apply defaults, and freeze them into payload."""
    from . import business_actions, system_actions

    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise business_actions._bad("请提供备货明细 items")
    if len(items) > business_actions._limits.get()["items"]:
        raise business_actions._bad(
            f"一张草稿最多 {business_actions._limits.get()['items']} 个品项，请分批下达或到页面操作"
        )
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict) or set(item) - business_actions._ITEM_KEYS:
            raise business_actions._bad(f"第 {index} 条备货明细含有无法识别的字段")
        code = business_actions._text(item, "productCode", 100)
        business_actions._quantity(item.get("plannedQuantity"), f"{code} ")

    today = (default_order_date or "").strip() or _shanghai_today()
    auto_filled: list[tuple[str, object]] = []

    for key, default_value in (
        ("warehouse", DEFAULT_WAREHOUSE),
        ("department", DEFAULT_DEPARTMENT),
        ("orderDate", today),
        ("planType", DEFAULT_PLAN_TYPE),
    ):
        top_supplied = _has_text(payload.get(key))
        used_default = False
        for item in items:
            if _has_text(item.get(key)):
                continue
            if key in item:
                item.pop(key, None)
            if not top_supplied:
                used_default = True
        if used_default:
            payload[key] = default_value
            auto_filled.append((key, default_value))
        elif top_supplied:
            payload[key] = str(payload[key]).strip()

    top_inspection = payload.get("requiresInspection")
    if top_inspection is not None and not isinstance(top_inspection, bool):
        raise business_actions._bad("requiresInspection 必须是布尔值")
    used_inspection_default = False
    for item in items:
        item_inspection = item.get("requiresInspection")
        if item_inspection is not None:
            if not isinstance(item_inspection, bool):
                raise business_actions._bad("requiresInspection 必须是布尔值")
            continue
        if "requiresInspection" in item:
            item.pop("requiresInspection", None)
        if top_inspection is None:
            used_inspection_default = True
    if used_inspection_default:
        payload["requiresInspection"] = False
        auto_filled.append(("requiresInspection", False))

    top_operator_supplied = _has_text(payload.get("operatorName"))
    missing_operator_indices: list[int] = []
    for index, item in enumerate(items):
        if _has_text(item.get("operatorName")):
            continue
        if "operatorName" in item:
            item.pop("operatorName", None)
        if not top_operator_supplied:
            missing_operator_indices.append(index)

    rows = system_actions.batch_plan_rows(payload)
    return rows, auto_filled, missing_operator_indices


def _auto_fill_label(key: str, value: object) -> str:
    if key == "warehouse":
        return f"仓库 {value}"
    if key == "department":
        return f"部门 {value}"
    if key == "orderDate":
        return f"下单日期 {value}"
    if key == "planType":
        return f"备货类型 {value}"
    if key == "operatorName":
        return f"对应运营 {value}"
    if key == "requiresInspection":
        return "默认不验货" if not value else "默认需验货"
    return f"{key} {value}"


def submit_lines(payload: dict, principal, pins: dict | None) -> list[str]:
    from . import business_actions

    frozen_order_date = str((pins or {}).get("_frozenOrderDate") or "").strip() or None
    rows, auto_filled, missing_operator_indices = prepare_submit_rows(
        payload,
        default_order_date=frozen_order_date,
    )
    confirmer = (pins or {}).get("confirmerUserId") or _bound_sender(principal)
    preview = _post(principal, {
        "action": "preview", "rows": rows, "acknowledgeStale": payload.get("acknowledgeStale") is True,
        "allowRepeat": payload.get("allowRepeat") is True, "confirmerUserId": confirmer,
    })
    clean = business_actions._clean
    if not preview.get("ok"):
        problems = preview.get("problems") or ["库存服务没有说明原因"]
        raise business_actions._bad("不能提交审批：\n" + "\n".join(clean(str(item)) for item in problems))
    if pins is not None:
        pins["submission"] = {"contentSha256": preview["contentSha256"], "confirmerUserId": confirmer}

    facts = {(item["productCode"], item["warehouse"]): item for item in preview["rows"]}

    # Freeze operatorName resolved by inventory_writer from confirmerUserId into payload.
    if missing_operator_indices:
        resolved_operators: list[str] = []
        for idx in missing_operator_indices:
            row = rows[idx]
            fact = facts.get((row["productCode"], row["warehouse"])) or {}
            resolved_op = str(fact.get("operatorName") or "").strip()
            if resolved_op:
                row["operatorName"] = resolved_op
                resolved_operators.append(resolved_op)
        unique_ops = list(dict.fromkeys(resolved_operators))
        if len(unique_ops) == 1:
            payload["operatorName"] = unique_ops[0]
            auto_filled.append(("operatorName", unique_ops[0]))
        elif unique_ops:
            raw_items = payload.get("items") or []
            for idx in missing_operator_indices:
                if idx < len(raw_items) and isinstance(raw_items[idx], dict):
                    raw_items[idx]["operatorName"] = rows[idx]["operatorName"]
            auto_filled.append(("operatorName", "、".join(unique_ops)))

    preview_auto_by_key: dict[tuple[str, str], dict[str, object]] = {}
    sales_zero_codes: list[str] = []
    brand_default_entries: list[tuple[str, str]] = []
    for entry in preview.get("autoFilled") or []:
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("productCode") or "")
        wh = str(entry.get("warehouse") or "")
        fields_list = [str(f) for f in (entry.get("fields") or [])]
        values_map = entry.get("values") if isinstance(entry.get("values"), dict) else {}
        preview_auto_by_key[(code, wh)] = {"fields": set(fields_list), "values": values_map}
        if "sales30dQuantity" in fields_list and code not in sales_zero_codes:
            sales_zero_codes.append(code)
        if "brand" in fields_list:
            brand_val = str(values_map.get("brand") or (facts.get((code, wh)) or {}).get("brand") or "志高")
            brand_default_entries.append((code, brand_val))

    detail = {}
    for row in rows:
        key = (row["productCode"], row["warehouse"])
        fact = facts[key]
        detail[key] = {
            **row,
            "productName": fact["productName"],
            "supplier": fact["supplier"],
            "brand": fact.get("brand"),
            "sales30dQuantity": fact.get("sales30dQuantity"),
            "_previewAuto": preview_auto_by_key.get(key) or {"fields": set(), "values": {}},
        }
    values = list(detail.values())
    common = [(key, label) for key, label in _FIELDS
              if values[0].get(key) not in (None, "") and len({str(row.get(key)) for row in values}) == 1]
    shared = {key for key, _label in common}

    def line(row: dict) -> str:
        extra = "".join(
            f"｜{label} {_value(key, row.get(key))}" for key, label in _FIELDS
            if key not in shared and key != "supplier" and row.get(key) not in (None, ""))
        row_auto_fields = row.get("_previewAuto", {}).get("fields") or set()
        if "brand" in row_auto_fields:
            brand_shown = clean(str(row.get("brand") or "志高"))
            extra += f"｜品牌 {brand_shown}（默认）"
        if "sales30dQuantity" in row_auto_fields:
            extra += "｜近30天销量 0（无记录按0）"
        return (f"  {clean(row['productCode'])} {clean(row['productName'])}｜{row['plannedQuantity']} 件{extra}")

    auto_parts = [clean(_auto_fill_label(key, val)) for key, val in auto_filled]
    if sales_zero_codes:
        if len(sales_zero_codes) == len(values):
            auto_parts.append("近30天销量无记录→按0填入")
        else:
            auto_parts.append(f"{clean('、'.join(sales_zero_codes))} 近30天销量无记录→按0填入")
    if brand_default_entries:
        default_brand = clean(brand_default_entries[0][1])
        brand_codes = [code for code, _ in brand_default_entries]
        if len(brand_codes) == len(values):
            auto_parts.append(f"ERP品牌为空→默认填{default_brand}")
        else:
            auto_parts.append(f"{clean('、'.join(brand_codes))} ERP品牌为空→默认填{default_brand}")

    approvals, total = preview["approvals"], preview["totalQuantity"]
    lines = [
        f"影响：新建 {len(values)} 条计划 → 写进备货表 → 发起 {len(approvals)} 张审批 → 发 1 条群消息。"
        "审批和群消息发出后，系统收不回。",
        "注意：发群时审批还没通过。之后被驳回，群消息也收不回。",
        f"数量：{len(values)} 个货品，共 {total} 件",
    ]
    if auto_parts:
        lines.append("自动补齐：" + "；".join(auto_parts))
    if preview.get("repeats"):
        lines.append("⚠️ 这些货品已经备过（提交过审批或已有确认的计划），确认后会再备一次，数量加在一起："
                     + "；".join(clean(str(item)) for item in preview["repeats"]))
    if preview.get("reminders"):
        lines.append("提醒：" + "；".join(clean(str(item)) for item in preview["reminders"]))
    for approval in approvals:
        if len(approvals) > 1:
            lines.append(f"{clean(approval['supplier'])}：")
        lines.extend(line(detail[code, approval["warehouse"]]) for code in approval["productCodes"])
    if common:
        lines.append("每条相同：" + "；".join(f"{label} {_value(key, values[0][key])}" for key, label in common))
    lines.append(f"发起审批：{len(approvals)} 张")
    for index, approval in enumerate(approvals, start=1):
        count, operator = approval["count"], clean(approval["operator"])
        pictures = (f"全部明细做成 {math.ceil(count / ROWS_PER_IMAGE)} 张图附上"
                    if count > 1 else "只有一个货品，不附图")
        who = (f"发起人 {operator}（就是你本人），由系统发起" if approval["mode"] == "system"
               else f"发起人 {operator}，要本人在备货表点“备货流程发起”")
        lines.append(f"  第 {index} 张：{clean(approval['supplier'])}，{count} 个货品，{approval['quantity']} 件。"
                     f"用 {clean(approval['mainProductCode'])} 这一行发起，{pictures}。{who}")
    group = preview["group"]
    mentions = "、".join("@" + clean(name) for name in group["mentions"])
    lines.append(f"发群消息：1 条，审批发起后马上发，不等通过。由「{group['robot']}」发到「{group['name']}」，{mentions}。"
                 "内容是上面的清单，按采购和工厂分段，末尾写“审批中，通过后再下单”")
    return lines


def _followup(payload: dict, principal) -> dict:
    return _post(principal, {
        "action": "followup", "step": str(payload.get("step") or ""), "approvalId": payload.get("approvalId")})


def _refuse_settled(payload: dict, principal) -> None:
    """补发的确认码：群消息已经另有结论时直接说清楚，别让他以为等一会儿还能确认。"""
    if payload.get("subAction") != FOLLOWUP or payload.get("step") != "resend_group":
        return
    try:
        closed = _followup(payload, principal).get("closed")
    except AiError:
        return  # 读不到的照原来的路走
    if closed:
        raise AiError(str(closed), "conflict", 409)


def followup_lines(payload: dict, principal) -> list[str]:
    from .business_actions import _clean

    answered = _followup(payload, principal)
    return [_clean(str(line)) if not str(line).startswith("  ") else "  " + _clean(str(line).strip())
            for line in answered["lines"]]


# -- 执行和结果 -------------------------------------------------------------

def execute(payload: dict, principal, *, request_id: str | None, pins: dict | None) -> dict:
    from . import system_actions

    if payload.get("subAction") == FOLLOWUP:
        answered = _post(
            principal, {"action": "followupRun", "step": payload["step"], "approvalId": payload["approvalId"],
                        "sourceKey": request_id or ""},
            timeout=150, request_id=system_actions._sub_request_id(request_id, "inv-follow"))
        return {"ok": True, "subAction": FOLLOWUP, "text": answered["text"]}
    approved = (pins or {}).get("submission")
    if not approved or not request_id:
        raise AiError("这张草稿没有经过内容核对，本次没有执行", "conflict", 409)
    result = _post(principal, {
        "action": "submit", "rows": system_actions.batch_plan_rows(payload),
        "acknowledgeStale": payload.get("acknowledgeStale") is True,
        "allowRepeat": payload.get("allowRepeat") is True,
        "confirmerUserId": approved["confirmerUserId"], "confirmerName": "",
        "sourceKey": request_id, "contentSha256": approved["contentSha256"],
    }, timeout=150, request_id=system_actions._sub_request_id(request_id, "inv-submit"))
    return {"ok": True, "subAction": SUBMIT, "submissionId": result.get("submissionId"),
            "planIds": result.get("planIds") or [], "importedCount": result.get("importedCount")}


def source_key(draft_id: str) -> str:
    """和执行时给库存服务的来源标识一致。"""
    return f"ai-act-{draft_id[:96]}"


def status(draft_id: str, principal) -> dict:
    return _post(principal, {"action": "status", "sourceKey": source_key(draft_id)}, timeout=15)


def confirmed_reply(item: dict, code: str, result: dict, principal) -> str:
    """确认码回过去之后说的话；不是这类动作返回空串。"""
    receipt = item.get("receipt") if isinstance(item.get("receipt"), dict) else {}
    done = receipt.get("result") if isinstance(receipt.get("result"), dict) else {}
    action = done.get("subAction")
    if action == FOLLOWUP:
        return str(done.get("text") or "已处理")
    if action != SUBMIT:
        return ""
    if result.get("replayed"):
        try:
            found = status(item["id"], principal)
        except AiError:
            return f"这次备货已经确认过了（确认码 {code}），没有再做一遍。"
        return str(found.get("text") or "这次备货已经确认过了，没有再做一遍。")
    return f"已开始，做完在这里告诉你，大约几分钟。（确认码 {code}）"


# -- 私聊里的几句话 ---------------------------------------------------------

def _understood(prompt: str) -> tuple[str, str]:
    """（回话的意思, 备货编号）；不是这几句返回两个空串。"""
    said = re.sub(r"\s+", "", prompt or "").rstrip(_SENTENCE_END)
    if word := REPLY_WORDS.get(said):
        return word, ""
    for pattern, word in _COMMANDS:
        if matched := pattern.fullmatch(said):
            return word, ":".join(part for part in matched.groups() if part)
    return "", ""


# -- “再备一次”只认本人这一句里明说的 --------------------------------------

# 只认得出的才放行：整个小句除了“再备一次／一批”，只剩货号、件数和几个客套、指代的词。
_QUOTED = re.compile(
    r"“[^”]*”|\"[^\"]*\"|「[^」]*」|『[^』]*』|‘[^’]*’|'[^']*'|《[^》]*》|（[^）]*）|\([^)]*\)|【[^】]*】")
_FILLER = (r"(?:那就|那|请|麻烦你?|帮我|我们|我|还是|还|就是|就|确实|确认|确定|明确|是|要|需要|各|给|把|这个|这批|货品|货"
           r"|[A-Za-z0-9][A-Za-z0-9\-_/.]*|[、和件台套个箱])*")
_AGAIN = re.compile(
    _FILLER + r"再(?:给|把)?" + _FILLER + r"备(?:一次|一批)" + _FILLER + r"(?:吧|啊|哈)?(?:提交审批)?")
# 任何一个小句里出现这些，整句都不算：在收回、在设条件、在照抄系统的提示。
_TAKEN_BACK = re.compile(
    r"请在指令里|请回复|算了|作废|先别|先不|取消|不要了|不用了|通知$|^(不要|不用|别)$|^如果|^要是|^假如|^万一"
    # 反审第 18 轮：逗号另起一句的问句、收回、条件和转述。
    r"|吗$|行不行|好不好|对不对|怎么|怎样|什么意思|错了|再想想|开玩笑|觉得|还是等|^等(到|我|通)|到货|下个?[月周]"
    r"|明天|以后|^(不|不能|不行|不对|不需要|没说要)$|^别给|原话|老板|让我|^要不$|^或者")
_RELAYED = re.compile(r"(说|讲|问|写道|回复|发|发来|要求)[：:，,]|^[^，。]{1,8}[：:]")  # 在转述别人的话


def said_again(words: str) -> bool:
    """这句话是不是本人明说要再备一次。拿不准一律不算，让他照提示回“再备一次”。"""
    if re.search(r"^\s*>", words or "", re.M):
        return False
    text = re.sub(r"\s+", "", _QUOTED.sub("＃", words or ""))
    if _RELAYED.search(text) or "？" in text or "?" in text:
        return False
    clauses = [clause for clause in re.split(r"[，,。！!；;：:、\n]", text) if clause]
    if any(_TAKEN_BACK.search(clause) for clause in clauses):
        return False
    return any(_AGAIN.fullmatch(clause) for clause in clauses)


def _words_of(principal) -> str:
    """这个人在私聊里正在处理的那一句原话；认不准是哪一句时返回空。"""
    from .dingtalk_models import AiDingTalkReceipt

    rows = list(AiDingTalkReceipt.objects.filter(
        status="running", session__owner_email__iexact=principal.email, session__conversation_type="1",
    ).values_list("prompt", "attachments_json")[:2])
    if len(rows) != 1 or "not_typed" in rows[0][1]:
        return ""
    return rows[0][0]


def drop_unsaid_repeat(payload, principal):
    """模型自己带上的“再备一次”不认：原话里没明说就去掉。建草稿时查一次。"""
    if not isinstance(payload, dict) or payload.get("subAction") != SUBMIT or payload.get("allowRepeat") is not True:
        return payload
    if said_again(_words_of(principal)):
        return payload
    return {key: value for key, value in payload.items() if key != "allowRepeat"}


def why_code_only(payload: dict) -> str:
    step = payload.get("step") if payload.get("subAction") == FOLLOWUP else ""
    if step in {"notify_purchase", "resend_group"}:
        return "它会发群消息"
    if step == "cancel_plans":
        return "它一次取消整张审批的计划"
    return "它会发起审批、发群消息"


def handle_reply(receipt, principal, session) -> str | None:
    """“继续”“已经发起了”等。没有等着的事时返回 None，按普通聊天处理。返回的文字已排好版。"""
    from . import action_drafts, business_actions, dingtalk_display
    from .project_models import AiConfirmedActionDraft

    if session.conversation_type != "1" or receipt.attachments_json != "[]":
        return None
    word, number = _understood(receipt.prompt)
    if not word or principal.role != "admin" or principal.scope is not None or not switches()["enabled"]:
        return None
    try:
        answered = _post(
            principal, {"action": "reply", "word": word, **({"number": number} if number else {})}, timeout=60)
    except AiError as error:
        return f"⚠️ 这次没有处理：{dingtalk_display.chat_lines(str(error))}"
    if not answered.get("handled"):
        return None
    text = dingtalk_display.chat_lines(str(answered["text"]))
    followup = answered.get("followup")
    if not followup:
        return text
    try:
        item = action_drafts.create_draft({
            "actionKind": "inventory_plan_action", "title": "备货审批后续", "sourceChannel": "dingtalk",
            "payload": {"subAction": FOLLOWUP, "step": followup["step"], "approvalId": followup["approvalId"]},
        }, principal)["item"]
    except AiError as error:
        return f"{text}\n\n⚠️ 这次没能出确认摘要：{dingtalk_display.chat_lines(str(error))}"
    business_actions.bind_conversation(item["id"], session.external_conversation_id, principal)
    row = AiConfirmedActionDraft.objects.get(id=item["id"])
    return text + dingtalk_display.business_block(row, "", False)


# -- 后台做完之后告诉确认人 -------------------------------------------------

def queue_notice(notice: dict, config: dict) -> bool:
    """放进机器人的发送队列，发回下单的那个私聊。放进去了（或早已放过）返回 True。"""
    from .dingtalk import guard, plain_reply
    from .dingtalk_display import chat_lines, paragraphs
    from .project_models import AiConfirmedActionDraft

    key = str(notice.get("sourceKey") or "")
    row = AiConfirmedActionDraft.objects.filter(id=key.removeprefix("ai-act-")).first()
    if not key.startswith("ai-act-") or row is None:
        return False
    conversation = str(json.loads(row.payload_json or "{}").get("sourceConversationId") or "")
    session = (m.AiDingTalkSession.objects.filter(
        conversation_type="1", external_conversation_id=conversation, owner_email=row.owner_email,
        config_digest=digest(config),
    ).order_by("-created_at").first())
    if session is None:
        return False  # 配置变过，等这个人下一次发消息建出新会话再送
    identifier = digest(["replenishment-notice", notice["submissionId"], notice["seq"]])
    message = paragraphs(chat_lines(plain_reply(_NOTICE_MARK.get(notice.get("kind"), "") + str(notice["text"]))))
    with dingtalk_colleague_scope(), mutation(guard(session, config)):
        m.AiDingTalkReceipt.objects.get_or_create(pk=identifier, defaults={
            "session": session, "payload_digest": identifier, "prompt": "", "reply": message,
            "status": "ready", "ack_status": "sent",
        })
    return True
