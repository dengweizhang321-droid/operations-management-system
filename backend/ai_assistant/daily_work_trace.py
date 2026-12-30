"""Daily work-trace aggregator, log-draft prompt, local Markdown ledger & DingTalk DM renderer.

Security & boundary guarantees:
- Strictly restricted to L1 unscoped admin (`dws_bridge.require_l1_admin`).
- Concurrent bounded collection across:
  1) DingTalk workspace via 5792 DWS bridge (`trace.dingtalk_daily`),
  2) Local host files + daily Google Chrome profiles + outer repo git via 5794 bridge,
  3) Ops system local actions strictly read-only from `ai_confirmed_action_drafts` (never non-`ai_*` domain tables).
- Explicit `sourceStatus`, `sourceAlerts`, and `allExternalSourcesFailed` so missing/TCC-denied sources
  are always surfaced prominently and never silently fabricated.
- Progressive structural JSON budget trimming (`<= 110,000` UTF-8 bytes for `scheduled`,
  `<= 34,000` chars for `interactive`) that never corrupts JSON.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
import copy
from datetime import datetime, timedelta, timezone as dt_timezone
import re
import time
from typing import Any
from zoneinfo import ZoneInfo

from . import dingtalk, dws_bridge, work_trace_bridge
from .policy import AiError, canonical
from .project_models import AiConfirmedActionDraft

SHANGHAI = ZoneInfo("Asia/Shanghai")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SCHEDULED_MAX_UTF8_BYTES = 110_000
INTERACTIVE_MAX_CHARS = 34_000
ARCHIVE_MAX_UTF8_BYTES = 450 * 1024
DINGTALK_MAX_REPLY_CHARS = 2700

WORK_TRACE_SYSTEM_PROMPT = """你正在为超级管理员撰写「每日工作日志草稿」，必须严格依据本轮 `<verified_monitor_facts>`（即 `verified_work_trace_facts`）中的实证痕迹，按《规划汇报与工作日志》第四节与实战复盘口径整理输出。

【输出格式硬要求】
1. 开头显式写明两行日期，再空一行进入正文（不要多余寒暄、不要输出 Markdown 管道表格 `|---|`）：
事实日期：<startDate>（若跨多日写 startDate ~ endDate）
填写日期：<事实日期次日或当天，对照 collectedAt 日期>

完成工作：

1、……
2、……
2. 按业务重要性从高到低输出简洁编号列表（正常 6–10 条；若当日实际工作事项少于 6 条，按实写出，绝不凑数或编造），保留可追溯的时间与文件名，明确区分状态：
   - 已交付/已落地/已执行：写明具体产出、结论或完成动作（标注「已完成」或陈述完成结果）；
   - 持续推进/讨论中：明确标注「推进中」及当日实际进展；
   - 仅查看文档/浏览页面/检索信息：仅在确有业务价值时合并概括，明确标注「仅查阅」。
3. 备货计划规则：对照 `dingtalk.stockPlanMessages`（`志高/特睿思备货计划群`），按商品名称和规格编码逐条区分品牌——志高商品的备货计入本人工作（写明商品、规格、数量、供应商、跟进人）；特睿思商品的备货不写入日志；品牌不明的列入附注待确认。群通知只证明备货计划已下发，无其他实证绝不写“已下单/已到货”。
4. 全量工作私聊规则：对照 `dingtalk.directMessages` 逐人核对来件、问题、请求与反馈——本人有回复或处理证据的写明实际动作；收到但未见本人回复/处理的列入附注「私聊来件待跟进」；本人自传（`isSelfTransfer=true`）仅作传输备份；绝不把对方或同事的成果算作本人完成。
5. 研发与上线三日期区分：对照 `opsSystem.publishedReceipt`（`MAC-PUBLISHED.json`）与 `git.commits`，严格区分开发提交、合并、上线三个日期；只有当日成功的生产发布回执（`publishedAt` 在目标日期且状态成功）才能证明当日上线，无当日成功回执绝不写成当日已上线。
6. 前日日志排重：对照 `dingtalk.recentReports` 排除无新增进展的旧项；若有新进展，只写目标日期的新增推进。
7. 末尾附简洁说明，覆盖四小块（无内容项可简写「无」或从略）：
   - 私聊来件与回复情况（含待跟进）
   - 同事和群内进展（非本人产出）
   - 未完成事项
   - 来源缺口（依据 `sourceStatus` / `sourceAlerts` 如实披露，严禁编造缺失来源内容）
8. 归档与提交口径：系统会自动将本草稿归档至系统 AI 对话与本机台账文件，不要在正文或注脚里写“未执行本机台账写入”或“本轮未写入台账”；只需在需要时说明本草稿不自动代交钉钉官方日志即可。
9. 隐私脱敏：严禁输出密钥、Token、Cookie、内部凭据、未脱敏原始私聊全文、手机号或与工作无关的个人浏览记录。"""


def _strip_nul(obj: Any) -> Any:
    """Strip NUL bytes recursively so PostgreSQL jsonb checks never reject facts_json."""
    if isinstance(obj, str):
        return obj.replace("\x00", "")
    if isinstance(obj, list):
        return [_strip_nul(item) for item in obj]
    if isinstance(obj, dict):
        return {str(k).replace("\x00", ""): _strip_nul(v) for k, v in obj.items()}
    return obj


def _parse_date_range(start_date: str | None, end_date: str | None) -> tuple[str, str, datetime, datetime]:
    default_date = (datetime.now(SHANGHAI).date() - timedelta(days=1)).isoformat()
    s_raw = (start_date or "").strip() if start_date is not None else ""
    e_raw = (end_date or "").strip() if end_date is not None else ""
    if not s_raw and not e_raw:
        s_raw = default_date
        e_raw = default_date
    elif s_raw and not e_raw:
        e_raw = s_raw
    elif e_raw and not s_raw:
        s_raw = e_raw

    if not _DATE_ONLY_RE.fullmatch(s_raw) or not _DATE_ONLY_RE.fullmatch(e_raw):
        raise AiError("startDate 与 endDate 必须为 YYYY-MM-DD 格式", "invalid_request", 400)
    try:
        start_d = datetime.strptime(s_raw, "%Y-%m-%d").date()
        end_d = datetime.strptime(e_raw, "%Y-%m-%d").date()
    except ValueError as err:
        raise AiError("startDate 或 endDate 不是合法日历日期", "invalid_request", 400) from err

    span_days = (end_d - start_d).days + 1
    if span_days < 1 or span_days > 7:
        raise AiError("日期跨度必须在 1~7 天内且 endDate >= startDate", "invalid_request", 400)

    start_utc = datetime(start_d.year, start_d.month, start_d.day, tzinfo=SHANGHAI).astimezone(dt_timezone.utc)
    end_utc = (datetime(end_d.year, end_d.month, end_d.day, tzinfo=SHANGHAI) + timedelta(days=1)).astimezone(dt_timezone.utc)
    return s_raw, e_raw, start_utc, end_utc


def _empty_dingtalk(status: str, error: str = "") -> dict[str, Any]:
    return {
        "status": status,
        "error": error,
        "warnings": [],
        "sectionStatus": {},
        "sentMessages": [],
        "chatFiles": [],
        "conversations": [],
        "projectGroupMessages": [],
        "stockPlanMessages": [],
        "directMessages": [],
        "driveRecent": {"edited": [], "viewed": []},
        "oa": {"submitted": [], "executed": []},
        "calendar": [],
        "todos": [],
        "recentReports": [],
    }


def _empty_local_files(status: str, error: str = "") -> dict[str, Any]:
    return {
        "status": status,
        "error": error,
        "spotlightEnabled": None,
        "rootStatuses": {},
        "snippetsExtracted": 0,
        "snippetsTruncated": False,
        "modifiedOrCreated": [],
        "viewedOnly": [],
    }


def _empty_chrome(status: str, error: str = "") -> dict[str, Any]:
    return {
        "status": status,
        "error": error,
        "profilesScanned": [],
        "localOpsSystemVisits": 0,
        "visits": [],
        "downloads": [],
    }


def _collect_dingtalk_track(
    start_date: str,
    end_date: str,
    budget_seconds: int,
    timeout: float,
    principal,
) -> tuple[dict[str, Any], bool]:
    """Return (dingtalk_block, usable_bool)."""
    try:
        resp = dws_bridge.call_readonly(
            "trace.dingtalk_daily",
            {"startDate": start_date, "endDate": end_date, "budgetSeconds": budget_seconds},
            principal,
            timeout=timeout,
        )
    except AiError as err:
        if err.code in ("dws_bridge_disabled", "dws_bridge_unconfigured"):
            return _empty_dingtalk("bridge_disabled", str(err)[:200]), False
        if err.code == "dws_bridge_unreachable":
            return _empty_dingtalk("bridge_unreachable", str(err)[:200]), False
        return _empty_dingtalk("partial_error", str(err)[:200]), False
    except Exception as err:
        return _empty_dingtalk("partial_error", f"{type(err).__name__}: {err}"[:200]), False

    if not isinstance(resp, dict) or resp.get("ok") is False:
        err_detail = str(resp.get("message") or resp.get("error") or "钉钉桥返回非成功状态")[:200] if isinstance(resp, dict) else "钉钉桥返回非对象"
        return _empty_dingtalk("partial_error", err_detail), False
    payload = resp.get("result") if isinstance(resp.get("result"), dict) else resp
    section_status = payload.get("sectionStatus") if isinstance(payload.get("sectionStatus"), dict) else {}
    warnings = [str(w)[:200] for w in (payload.get("warnings") or []) if w] if isinstance(payload.get("warnings"), list) else []

    ok_sections = [k for k, v in section_status.items() if v == "ok"]
    bad_sections = [k for k, v in section_status.items() if v != "ok"]
    if section_status:
        if not bad_sections:
            status = "ok"
            usable = True
            err_msg = ""
        elif ok_sections:
            status = "partial_error"
            usable = True
            err_msg = f"部分钉钉子项未完成（{', '.join(bad_sections[:6])}）"
        else:
            status = "partial_error"
            usable = False
            err_msg = f"钉钉各子项均采集失败（{', '.join(bad_sections[:6])}）"
    else:
        status = "partial_error"
        usable = False
        err_msg = "钉钉工作区返回缺少 sectionStatus 状态摘要"

    drive_raw = payload.get("driveRecent") if isinstance(payload.get("driveRecent"), dict) else {}
    oa_raw = payload.get("oa") if isinstance(payload.get("oa"), dict) else {}
    block = {
        "status": status,
        "error": err_msg,
        "warnings": warnings[:30],
        "sectionStatus": section_status,
        "sentMessages": list(payload.get("sentMessages") or []),
        "chatFiles": list(payload.get("chatFiles") or []),
        "conversations": list(payload.get("conversations") or []),
        "projectGroupMessages": list(payload.get("projectGroupMessages") or []),
        "stockPlanMessages": list(payload.get("stockPlanMessages") or []),
        "directMessages": list(payload.get("directMessages") or []),
        "driveRecent": {
            "edited": list(drive_raw.get("edited") or []),
            "viewed": list(drive_raw.get("viewed") or []),
        },
        "oa": {
            "submitted": list(oa_raw.get("submitted") or []),
            "executed": list(oa_raw.get("executed") or []),
        },
        "calendar": list(payload.get("calendar") or []),
        "todos": list(payload.get("todos") or []),
        "recentReports": list(payload.get("recentReports") or []),
    }
    return block, usable


def _derive_files_status(files_raw: dict[str, Any], warnings: list[str]) -> tuple[str, bool, str]:
    root_statuses = files_raw.get("rootStatuses") if isinstance(files_raw.get("rootStatuses"), dict) else {}
    statuses = list(root_statuses.values())
    denied_roots = [k for k, v in root_statuses.items() if v == "tcc_permission_denied"]
    ok_roots = [k for k, v in root_statuses.items() if v == "ok"]
    err_roots = [k for k, v in root_statuses.items() if isinstance(v, str) and v.startswith("error:")]
    unknown_roots = [
        k for k, v in root_statuses.items()
        if v not in ("ok", "not_found", "tcc_permission_denied")
        and not (isinstance(v, str) and v.startswith("error:"))
    ]
    _NON_FATAL_FILE_WARN_MARKERS = (
        "spotlight_check",
        "scandir_bounded",
        "snippet_budget_exhausted",
        "snippet_timeout:",
        "snippet_error:",
    )
    file_error_warnings = [
        str(w)
        for w in warnings
        if str(w).startswith("files:")
        and not any(marker in str(w) for marker in _NON_FATAL_FILE_WARN_MARKERS)
    ]

    if not root_statuses:
        detail = "; ".join(file_error_warnings[:3]) if file_error_warnings else "本机文件目录状态缺失"
        return "partial_error", False, detail
    if denied_roots and not ok_roots:
        return "tcc_permission_denied", False, f"以下目录缺少磁盘访问权限：{', '.join(denied_roots)}"
    if denied_roots and ok_roots:
        return "partial_tcc_denied", True, f"部分目录缺少磁盘访问权限：{', '.join(denied_roots)}"
    if err_roots and not ok_roots:
        return "partial_error", False, f"目录读取异常：{', '.join(err_roots)}"
    if err_roots and ok_roots:
        return "partial_error", True, f"部分目录读取异常：{', '.join(err_roots)}"
    if unknown_roots:
        return "partial_error", bool(ok_roots), f"部分目录状态异常：{', '.join(unknown_roots)}"
    if file_error_warnings:
        return "partial_error", bool(ok_roots), "; ".join(file_error_warnings[:3])
    if statuses and not ok_roots and all(v == "not_found" for v in statuses):
        return "ok", True, ""
    return "ok", True, ""


def _collect_local_track(
    start_date: str,
    end_date: str,
    include_doc_snippets: bool,
    budget_seconds: int,
    timeout: float,
    principal,
) -> tuple[dict[str, Any], bool, dict[str, Any], bool, dict[str, Any]]:
    """Return (local_files_block, files_usable, chrome_block, chrome_usable, git_block)."""
    try:
        resp = work_trace_bridge.collect_local_traces(
            {
                "startDate": start_date,
                "endDate": end_date,
                "includeDocSnippets": bool(include_doc_snippets),
                "budgetSeconds": budget_seconds,
            },
            principal,
            timeout=timeout,
        )
    except AiError as err:
        if err.code in ("work_trace_bridge_disabled", "work_trace_bridge_unconfigured"):
            st = "bridge_disabled"
        elif err.code == "work_trace_bridge_unreachable":
            st = "bridge_unreachable"
        elif err.code == "tcc_permission_denied":
            st = "tcc_permission_denied"
        else:
            st = "partial_error"
        msg = str(err)[:200]
        return (
            _empty_local_files(st, msg),
            False,
            _empty_chrome(st, msg),
            False,
            {"status": st, "commits": [], "publishedReceipt": None},
        )
    except Exception as err:
        msg = f"{type(err).__name__}: {err}"[:200]
        return (
            _empty_local_files("partial_error", msg),
            False,
            _empty_chrome("partial_error", msg),
            False,
            {"status": "partial_error", "commits": [], "publishedReceipt": None},
        )

    if not isinstance(resp, dict) or resp.get("ok") is not True:
        msg = (
            str(resp.get("message") or resp.get("error") or "本机工作痕迹桥返回非成功状态")[:200]
            if isinstance(resp, dict)
            else "本机工作痕迹桥返回格式无效"
        )
        return (
            _empty_local_files("partial_error", msg),
            False,
            _empty_chrome("partial_error", msg),
            False,
            {"status": "partial_error", "commits": [], "publishedReceipt": None},
        )

    warnings = [str(w)[:200] for w in (resp.get("warnings") or []) if w] if isinstance(resp.get("warnings"), list) else []
    files_raw = resp.get("files") if isinstance(resp.get("files"), dict) else {}
    chrome_raw = resp.get("chrome") if isinstance(resp.get("chrome"), dict) else {}
    git_raw = resp.get("git") if isinstance(resp.get("git"), dict) else {}

    f_status, f_usable, f_err = _derive_files_status(files_raw, warnings)
    local_files = {
        "status": f_status,
        "error": f_err,
        "spotlightEnabled": files_raw.get("spotlightEnabled"),
        "rootStatuses": files_raw.get("rootStatuses") if isinstance(files_raw.get("rootStatuses"), dict) else {},
        "snippetsExtracted": int(files_raw.get("snippetsExtracted") or 0),
        "snippetsTruncated": bool(files_raw.get("snippetsTruncated")),
        "modifiedOrCreated": list(files_raw.get("modifiedOrCreated") or []),
        "viewedOnly": list(files_raw.get("viewedOnly") or []),
    }

    raw_c_status = chrome_raw.get("status")
    c_status = str(raw_c_status).strip() if isinstance(raw_c_status, str) and raw_c_status.strip() else "partial_error"
    c_usable = c_status in ("ok", "partial_tcc_denied")
    chrome = {
        "status": c_status,
        "error": str(chrome_raw.get("message") or ("" if c_usable else "Chrome 浏览记录状态缺失或异常"))[:200],
        "profilesScanned": list(chrome_raw.get("profilesScanned") or []),
        "localOpsSystemVisits": int(chrome_raw.get("localOpsSystemVisits") or 0),
        "visits": list(chrome_raw.get("visits") or []),
        "downloads": list(chrome_raw.get("downloads") or []),
    }

    raw_pub = git_raw.get("publishedReceipt")
    git = {
        "status": str(git_raw.get("status") or "unconfigured"),
        "commits": list(git_raw.get("commits") or []),
        "publishedReceipt": raw_pub if isinstance(raw_pub, dict) else None,
    }
    return local_files, f_usable, chrome, c_usable, git


def _collect_ops_system_track(principal, start_utc: datetime, end_utc: datetime) -> dict[str, Any]:
    """Read-only query against `ai_confirmed_action_drafts` ONLY (never non-`ai_*` domain tables)."""
    try:
        rows = list(
            AiConfirmedActionDraft.objects.filter(
                owner_email=principal.email.lower(),
                status="executed",
                executed_at__gte=start_utc,
                executed_at__lt=end_utc,
            )
            .order_by("-executed_at")
            .only("id", "action_kind", "title", "executed_at")[:60]
        )
        actions = [
            {
                "id": row.id,
                "actionKind": row.action_kind,
                "title": str(row.title or "")[:160],
                "executedAt": (
                    row.executed_at.astimezone(SHANGHAI).isoformat(timespec="seconds")
                    if row.executed_at is not None
                    else None
                ),
            }
            for row in rows
        ]
        return {"status": "ok", "error": "", "executedActions": actions}
    except Exception as err:
        return {
            "status": "partial_error",
            "error": f"读取运营系统操作记录失败：{type(err).__name__}",
            "executedActions": [],
        }


def _build_source_alerts(
    dingtalk: dict[str, Any],
    local_files: dict[str, Any],
    chrome: dict[str, Any],
    ops_system: dict[str, Any],
) -> list[str]:
    alerts: list[str] = []

    dt_st = dingtalk["status"]
    if dt_st == "bridge_disabled":
        alerts.append("⚠️ 钉钉工作区未读到：宿主机 5792 DWS 桥未启用或未配置")
    elif dt_st == "bridge_unreachable":
        alerts.append("⚠️ 钉钉工作区未读到：无法连接宿主机 5792 DWS 桥或采集超时")
    elif dt_st != "ok":
        detail = dingtalk.get("error") or dt_st
        alerts.append(f"⚠️ 钉钉工作区未完整读到：{detail}")

    f_st = local_files["status"]
    if f_st == "tcc_permission_denied":
        alerts.append("⚠️ 本机电脑文件未读到：缺少 macOS 完全磁盘访问权限（FDA）或目录权限")
    elif f_st == "partial_tcc_denied":
        detail = local_files.get("error") or "部分目录缺少磁盘权限"
        alerts.append(f"⚠️ 本机电脑文件部分未读到：{detail}")
    elif f_st == "bridge_disabled":
        alerts.append("⚠️ 本机电脑文件未读到：5794 本机工作痕迹桥未启用或未配置")
    elif f_st == "bridge_unreachable":
        alerts.append("⚠️ 本机电脑文件未读到：无法连接 5794 本机工作痕迹桥")
    elif f_st != "ok":
        detail = local_files.get("error") or f_st
        alerts.append(f"⚠️ 本机电脑文件采集异常：{detail}")
    elif local_files.get("spotlightEnabled") is False:
        alerts.append("⚠️ Spotlight 索引未启用：仅按文件系统扫描，可能遗漏「仅打开查阅」文件")

    c_st = chrome["status"]
    if c_st == "tcc_permission_denied":
        alerts.append("⚠️ Chrome 浏览记录未读到：缺少 macOS 完全磁盘访问权限（FDA）")
    elif c_st == "partial_tcc_denied":
        alerts.append("⚠️ Chrome 浏览记录部分 Profile 未读到：缺少 macOS 完全磁盘访问权限（FDA）")
    elif c_st == "bridge_disabled":
        alerts.append("⚠️ Chrome 浏览记录未读到：5794 本机工作痕迹桥未启用或未配置")
    elif c_st == "bridge_unreachable":
        alerts.append("⚠️ Chrome 浏览记录未读到：无法连接 5794 本机工作痕迹桥")
    elif c_st == "not_found":
        alerts.append("⚠️ Chrome 浏览记录未读到：本机未检测到 Google Chrome 数据目录")
    elif c_st != "ok":
        detail = chrome.get("error") or c_st
        alerts.append(f"⚠️ Chrome 浏览记录采集异常：{detail}")

    ops_st = ops_system["status"]
    if ops_st != "ok":
        detail = ops_system.get("error") or ops_st
        alerts.append(f"⚠️ 运营系统操作记录未读到：{detail}")

    return alerts


def _compute_summary_counts(
    dingtalk: dict[str, Any],
    local_files: dict[str, Any],
    chrome: dict[str, Any],
    git: dict[str, Any],
    ops_system: dict[str, Any],
) -> dict[str, int]:
    proj_msgs = sum(
        len(g.get("messages") or [])
        for g in (dingtalk.get("projectGroupMessages") or [])
        if isinstance(g, dict)
    )
    drive = dingtalk.get("driveRecent") or {}
    oa = dingtalk.get("oa") or {}
    return {
        "dingtalkMessages": len(dingtalk.get("sentMessages") or []) + proj_msgs,
        "dingtalkStockPlan": len(dingtalk.get("stockPlanMessages") or []),
        "dingtalkDirectPeers": len(dingtalk.get("directMessages") or []),
        "dingtalkFiles": len(dingtalk.get("chatFiles") or []),
        "dingtalkDocs": len(drive.get("edited") or []) + len(drive.get("viewed") or []),
        "dingtalkOa": len(oa.get("submitted") or []) + len(oa.get("executed") or []),
        "dingtalkCalendar": len(dingtalk.get("calendar") or []),
        "dingtalkTodos": len(dingtalk.get("todos") or []),
        "localFilesModified": len(local_files.get("modifiedOrCreated") or []),
        "localFilesViewed": len(local_files.get("viewedOnly") or []),
        "chromeVisits": len(chrome.get("visits") or []),
        "chromeDownloads": len(chrome.get("downloads") or []),
        "opsActions": len(ops_system.get("executedActions") or []),
        "gitCommits": len(git.get("commits") or []),
    }


def _serialized_size(facts: dict[str, Any], mode: str) -> int:
    text = canonical(facts)
    return len(text.encode("utf-8")) if mode == "scheduled" else len(text)


def _trim_facts_to_budget(facts: dict[str, Any], *, mode: str) -> dict[str, Any]:
    """Progressively trim low-priority lists/snippets while keeping valid JSON structure."""
    limit = SCHEDULED_MAX_UTF8_BYTES if mode == "scheduled" else INTERACTIVE_MAX_CHARS
    if _serialized_size(facts, mode) <= limit:
        return facts

    trimmed = copy.deepcopy(facts)
    truncated: dict[str, int] = dict(trimmed.get("truncatedCounts") or {})
    trimmed["truncatedCounts"] = truncated

    def _over() -> bool:
        return _serialized_size(trimmed, mode) > limit

    def _note(key: str, removed: int) -> None:
        if removed > 0:
            truncated[key] = truncated.get(key, 0) + removed

    # Pass 1: shorten document snippets progressively
    for max_snip in (240, 100, 0):
        if not _over():
            return trimmed
        mod_list = trimmed.get("localFiles", {}).get("modifiedOrCreated") or []
        snip_cut = 0
        for item in mod_list:
            if not isinstance(item, dict) or "snippet" not in item:
                continue
            val = str(item.get("snippet") or "")
            if max_snip == 0:
                item.pop("snippet", None)
                snip_cut += 1
            elif len(val) > max_snip:
                item["snippet"] = val[:max_snip]
                snip_cut += 1
        if snip_cut:
            _note("localFiles.snippets", snip_cut)

    # Pass 2: trim lists from lowest to highest priority in progressively tighter rounds
    list_targets = (
        ("localFiles.viewedOnly", lambda f: f["localFiles"]["viewedOnly"], (25, 10, 4, 0)),
        ("chrome.visits", lambda f: f["chrome"]["visits"], (30, 15, 6, 0)),
        ("dingtalk.conversations", lambda f: f["dingtalk"]["conversations"], (25, 12, 5, 0)),
        ("dingtalk.driveRecent.viewed", lambda f: f["dingtalk"]["driveRecent"]["viewed"], (15, 8, 3, 0)),
        ("dingtalk.sentMessages", lambda f: f["dingtalk"]["sentMessages"], (40, 20, 10, 3)),
        ("dingtalk.chatFiles", lambda f: f["dingtalk"]["chatFiles"], (30, 15, 6, 2)),
        ("localFiles.modifiedOrCreated", lambda f: f["localFiles"]["modifiedOrCreated"], (35, 20, 10, 4)),
        ("chrome.downloads", lambda f: f["chrome"]["downloads"], (25, 12, 5, 2)),
        ("dingtalk.recentReports", lambda f: f["dingtalk"]["recentReports"], (6, 4, 2, 1)),
        ("dingtalk.stockPlanMessages", lambda f: f["dingtalk"]["stockPlanMessages"], (35, 20, 10, 4)),
        ("dingtalk.driveRecent.edited", lambda f: f["dingtalk"]["driveRecent"]["edited"], (15, 8, 4, 2)),
        ("dingtalk.oa.submitted", lambda f: f["dingtalk"]["oa"]["submitted"], (15, 8, 4, 2)),
        ("dingtalk.oa.executed", lambda f: f["dingtalk"]["oa"]["executed"], (15, 8, 4, 2)),
        ("dingtalk.calendar", lambda f: f["dingtalk"]["calendar"], (15, 8, 4, 2)),
        ("dingtalk.todos", lambda f: f["dingtalk"]["todos"], (15, 8, 4, 2)),
        ("git.commits", lambda f: f["git"]["commits"], (20, 10, 5, 2)),
        ("opsSystem.executedActions", lambda f: f["opsSystem"]["executedActions"], (25, 12, 6, 2)),
    )

    for round_idx in range(4):
        if not _over():
            return trimmed
        # Trim nested projectGroupMessages per round
        proj_groups = trimmed.get("dingtalk", {}).get("projectGroupMessages") or []
        per_group_cap = (20, 10, 4, 1)[round_idx]
        proj_removed = 0
        for grp in proj_groups:
            if isinstance(grp, dict) and isinstance(grp.get("messages"), list):
                msgs = grp["messages"]
                if len(msgs) > per_group_cap:
                    proj_removed += len(msgs) - per_group_cap
                    del msgs[per_group_cap:]
        _note("dingtalk.projectGroupMessages", proj_removed)
        if not _over():
            return trimmed

        # Trim nested directMessages (per-peer messages first, then peer count)
        dm_peers = trimmed.get("dingtalk", {}).get("directMessages") or []
        dm_msg_cap = (12, 6, 3, 1)[round_idx]
        dm_peer_cap = (20, 12, 6, 3)[round_idx]
        dm_removed = 0
        for peer in dm_peers:
            if isinstance(peer, dict) and isinstance(peer.get("messages"), list):
                msgs = peer["messages"]
                if len(msgs) > dm_msg_cap:
                    dm_removed += len(msgs) - dm_msg_cap
                    del msgs[dm_msg_cap:]
        if isinstance(dm_peers, list) and len(dm_peers) > dm_peer_cap:
            dm_removed += len(dm_peers) - dm_peer_cap
            del dm_peers[dm_peer_cap:]
        _note("dingtalk.directMessages", dm_removed)
        if not _over():
            return trimmed

        for label, getter, caps in list_targets:
            lst = getter(trimmed)
            cap = caps[round_idx]
            if isinstance(lst, list) and len(lst) > cap:
                removed = len(lst) - cap
                del lst[cap:]
                _note(label, removed)
                if not _over():
                    return trimmed

    # Pass 3: shrink text fields in remaining entries if still over budget
    for max_len in (120, 60, 30):
        if not _over():
            return trimmed
        for seq in (
            trimmed["dingtalk"]["sentMessages"],
            trimmed["dingtalk"]["stockPlanMessages"],
            trimmed["dingtalk"]["recentReports"],
            trimmed["localFiles"]["modifiedOrCreated"],
            trimmed["chrome"]["visits"],
            trimmed["git"]["commits"],
            trimmed["opsSystem"]["executedActions"],
        ):
            for item in seq:
                if not isinstance(item, dict):
                    continue
                for field in ("text", "summary", "title", "url", "subject", "path"):
                    if isinstance(item.get(field), str) and len(item[field]) > max_len:
                        item[field] = item[field][:max_len]
        for grp in trimmed["dingtalk"].get("projectGroupMessages") or []:
            if isinstance(grp, dict):
                for m in grp.get("messages") or []:
                    if isinstance(m, dict) and isinstance(m.get("text"), str) and len(m["text"]) > max_len:
                        m["text"] = m["text"][:max_len]
        for peer in trimmed["dingtalk"].get("directMessages") or []:
            if isinstance(peer, dict):
                for m in peer.get("messages") or []:
                    if isinstance(m, dict) and isinstance(m.get("text"), str) and len(m["text"]) > max_len:
                        m["text"] = m["text"][:max_len]

    # Pass 4: emergency tail clear on detail arrays while preserving metadata/alerts/status
    if _over():
        for label, getter, _ in list_targets:
            lst = getter(trimmed)
            if isinstance(lst, list) and lst:
                _note(label, len(lst))
                lst.clear()
                if not _over():
                    return trimmed
        pg = trimmed["dingtalk"].get("projectGroupMessages")
        if isinstance(pg, list) and pg:
            _note("dingtalk.projectGroupMessages", len(pg))
            pg.clear()
        dm = trimmed["dingtalk"].get("directMessages")
        if isinstance(dm, list) and dm:
            _note("dingtalk.directMessages", len(dm))
            dm.clear()

    return trimmed


def collect_work_traces(
    principal,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    include_doc_snippets: bool = True,
    budget_seconds: int = 20,
    mode: str = "interactive",
) -> dict[str, Any]:
    """Concurrently collect DingTalk + Local Files/Chrome/Git + Ops System traces for L1 admin."""
    work_trace_bridge.require_human_l1_admin(principal)
    norm_mode = "scheduled" if mode == "scheduled" else "interactive"
    s_date, e_date, start_utc, end_utc = _parse_date_range(start_date, end_date)

    max_budget = 60 if norm_mode == "scheduled" else 22
    try:
        eff_budget = max(5, min(int(budget_seconds), max_budget))
    except (TypeError, ValueError):
        eff_budget = 60 if norm_mode == "scheduled" else 20

    dingtalk_budget = min(52, eff_budget - 4) if norm_mode == "scheduled" else min(18, max(5, eff_budget - 2))
    dingtalk_timeout = min(62.0, float(eff_budget) + 2.0) if norm_mode == "scheduled" else min(23.0, float(eff_budget) + 1.0)
    local_budget = min(40, eff_budget - 4) if norm_mode == "scheduled" else min(16, max(5, eff_budget - 2))
    local_timeout = float(min(48.0, eff_budget)) if norm_mode == "scheduled" else float(min(21.5, eff_budget))

    started = time.monotonic()
    deadline = started + float(eff_budget)

    # Run remote bridge tracks concurrently in ThreadPoolExecutor while reading the lightweight
    # local `ai_confirmed_action_drafts` table on the caller thread (keeps TestCase transaction visibility
    # and avoids leaking extra DB connections across worker threads).
    pool = ThreadPoolExecutor(max_workers=3)
    try:
        fut_dt = pool.submit(_collect_dingtalk_track, s_date, e_date, dingtalk_budget, dingtalk_timeout, principal)
        fut_local = pool.submit(
            _collect_local_track,
            s_date,
            e_date,
            bool(include_doc_snippets),
            local_budget,
            local_timeout,
            principal,
        )
        ops_system = _collect_ops_system_track(principal, start_utc, end_utc)

        wait_left = max(0.5, deadline - time.monotonic())
        done, _ = futures_wait([fut_dt, fut_local], timeout=wait_left)

        if fut_dt in done:
            try:
                dingtalk, dt_usable = fut_dt.result(timeout=0)
            except Exception as err:
                dingtalk = _empty_dingtalk("partial_error", f"{type(err).__name__}: {err}"[:200])
                dt_usable = False
        else:
            fut_dt.cancel()
            dingtalk = _empty_dingtalk("bridge_unreachable", "钉钉采集超出总时间预算")
            dt_usable = False

        if fut_local in done:
            try:
                local_files, files_usable, chrome, chrome_usable, git = fut_local.result(timeout=0)
            except Exception as err:
                msg = f"{type(err).__name__}: {err}"[:200]
                local_files = _empty_local_files("partial_error", msg)
                chrome = _empty_chrome("partial_error", msg)
                git = {"status": "partial_error", "commits": [], "publishedReceipt": None}
                files_usable = False
                chrome_usable = False
        else:
            fut_local.cancel()
            msg = "本机工作痕迹桥采集超出总时间预算"
            local_files = _empty_local_files("bridge_unreachable", msg)
            chrome = _empty_chrome("bridge_unreachable", msg)
            git = {"status": "bridge_unreachable", "commits": [], "publishedReceipt": None}
            files_usable = False
            chrome_usable = False
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    ops_system["publishedReceipt"] = git.get("publishedReceipt")

    source_status = {
        "dingtalk": dingtalk["status"],
        "localFiles": local_files["status"],
        "chrome": chrome["status"],
        "opsSystem": ops_system["status"],
    }
    source_alerts = _build_source_alerts(dingtalk, local_files, chrome, ops_system)
    all_external_failed = (not dt_usable) and (not files_usable) and (not chrome_usable)

    elapsed_ms = int((time.monotonic() - started) * 1000)
    facts: dict[str, Any] = {
        "startDate": s_date,
        "endDate": e_date,
        "mode": norm_mode,
        "collectedAt": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "elapsedMs": elapsed_ms,
        "sourceStatus": source_status,
        "sourceAlerts": source_alerts,
        "allExternalSourcesFailed": all_external_failed,
        "summaryCounts": _compute_summary_counts(dingtalk, local_files, chrome, git, ops_system),
        "truncatedCounts": {},
        "dingtalk": dingtalk,
        "localFiles": local_files,
        "chrome": chrome,
        "git": git,
        "opsSystem": ops_system,
    }
    return _trim_facts_to_budget(_strip_nul(facts), mode=norm_mode)


def _date_label(facts: dict[str, Any]) -> str:
    s = str(facts.get("startDate") or "")
    e = str(facts.get("endDate") or s)
    return s if not e or s == e else f"{s} ~ {e}"


def render_archive_markdown(facts: dict[str, Any], model_reply: str) -> str:
    """Render 5-section Markdown work trace ledger strictly capped at <= 450 KB UTF-8."""
    dlabel = _date_label(facts)
    collected_at = str(facts.get("collectedAt") or datetime.now(SHANGHAI).isoformat(timespec="seconds"))
    status_map = facts.get("sourceStatus") if isinstance(facts.get("sourceStatus"), dict) else {}
    counts = facts.get("summaryCounts") if isinstance(facts.get("summaryCounts"), dict) else {}
    alerts = [str(a) for a in (facts.get("sourceAlerts") or []) if a]

    header_lines = [
        f"# 每日工作痕迹与日志草稿（{dlabel}）",
        "",
        f"- **事实日期**：{dlabel}（Asia/Shanghai）",
        f"- **生成时间**：{collected_at}",
        f"- **采集模式**：{facts.get('mode') or 'scheduled'}",
        f"- **来源状态**：钉钉 `{status_map.get('dingtalk', 'unknown')}` | 电脑文件 `{status_map.get('localFiles', 'unknown')}` | Chrome `{status_map.get('chrome', 'unknown')}` | 运营系统 `{status_map.get('opsSystem', 'unknown')}`",
        (
            f"- **汇总计数**：钉钉消息 {counts.get('dingtalkMessages', 0)} · 备货群 {counts.get('dingtalkStockPlan', 0)} · "
            f"私聊联系人 {counts.get('dingtalkDirectPeers', 0)} · 聊天文件 {counts.get('dingtalkFiles', 0)} · "
            f"云盘文档 {counts.get('dingtalkDocs', 0)} · 审批 {counts.get('dingtalkOa', 0)} · "
            f"电脑产出 {counts.get('localFilesModified', 0)} · 仅查阅 {counts.get('localFilesViewed', 0)} · "
            f"Chrome 浏览 {counts.get('chromeVisits', 0)} · 下载 {counts.get('chromeDownloads', 0)} · "
            f"系统操作 {counts.get('opsActions', 0)} · Git 提交 {counts.get('gitCommits', 0)}"
        ),
        "",
    ]
    if alerts:
        header_lines.append("## ⚠️ 未读到来源提醒")
        header_lines.append("")
        for a in alerts:
            header_lines.append(f"- {a}")
        header_lines.append("")

    sec1_lines = [
        "## 1. 每日工作日志草稿",
        "",
        (model_reply or "").strip() or "（无模型日志正文）",
        "",
    ]

    # Section 2: DingTalk
    dt = facts.get("dingtalk") if isinstance(facts.get("dingtalk"), dict) else {}
    sec2_lines = ["## 2. 钉钉沟通、文件、文档、审批明细", ""]
    if dt.get("status") != "ok":
        sec2_lines.append(f"- 状态：`{dt.get('status')}` {dt.get('error') or ''}".strip())
    convs = dt.get("conversations") or []
    if convs:
        sec2_lines.append(f"### 活跃会话（{len(convs)}）")
        for c in convs:
            if isinstance(c, dict):
                sec2_lines.append(f"- {c.get('title') or '未命名会话'}（类型：{c.get('type') or '-'}，最后活跃：{c.get('lastActiveAt') or '-'}）")
    sent_msgs = dt.get("sentMessages") or []
    if sent_msgs:
        sec2_lines.append(f"### 本人发言摘要（{len(sent_msgs)}）")
        for m in sent_msgs:
            if isinstance(m, dict):
                sec2_lines.append(f"- [{m.get('sentAt') or '-'}] **{m.get('groupName') or '单聊/群聊'}**：{m.get('text') or ''}")
    proj_groups = dt.get("projectGroupMessages") or []
    for grp in proj_groups:
        if isinstance(grp, dict) and grp.get("messages"):
            sec2_lines.append(f"### 重点项目群 · {grp.get('groupName') or ''}（{len(grp['messages'])}）")
            for m in grp["messages"]:
                if isinstance(m, dict):
                    sec2_lines.append(f"- [{m.get('sentAt') or '-'}] {m.get('senderName') or ''}：{m.get('text') or ''}")
    stock_plan_msgs = dt.get("stockPlanMessages") or []
    if stock_plan_msgs:
        sec2_lines.append(f"### 备货计划群明细（{len(stock_plan_msgs)}）")
        for m in stock_plan_msgs:
            if isinstance(m, dict):
                sec2_lines.append(f"- [{m.get('sentAt') or '-'}] {m.get('senderName') or ''}：{m.get('text') or ''}")
    direct_peers = dt.get("directMessages") or []
    if direct_peers:
        sec2_lines.append(f"### 全量工作私聊明细（{len(direct_peers)} 位联系人）")
        for peer in direct_peers:
            if not isinstance(peer, dict):
                continue
            pname = peer.get("peerName") or "未知联系人"
            if peer.get("isSelfTransfer"):
                tag = "本人自传备份"
            else:
                tag = f"收 {peer.get('receivedCount', 0)} / 发 {peer.get('sentCount', 0)} · {'本人已回复' if peer.get('repliedByMe') else '未见本人回复'}"
            sec2_lines.append(f"#### {pname}（{tag}）")
            for m in peer.get("messages") or []:
                if isinstance(m, dict):
                    dir_label = "我发" if m.get("direction") == "sent" else "来件"
                    sec2_lines.append(f"- [{m.get('sentAt') or '-'}] ({dir_label}) {m.get('senderName') or ''}：{m.get('text') or ''}")
    chat_files = dt.get("chatFiles") or []
    if chat_files:
        sec2_lines.append(f"### 聊天收发文件（{len(chat_files)}）")
        for f in chat_files:
            if isinstance(f, dict):
                sec2_lines.append(f"- [{f.get('sentAt') or '-'}] {f.get('fileName') or ''}（{f.get('groupName') or '-'} / {f.get('senderName') or '-'}）")
    drive = dt.get("driveRecent") if isinstance(dt.get("driveRecent"), dict) else {}
    for label, key in (("云盘/文档新建或编辑", "edited"), ("云盘/文档仅查阅", "viewed")):
        items = drive.get(key) or []
        if items:
            sec2_lines.append(f"### {label}（{len(items)}）")
            for it in items:
                if isinstance(it, dict):
                    sec2_lines.append(f"- [{it.get('timeIso') or '-'}] {it.get('name') or ''}")
    oa = dt.get("oa") if isinstance(dt.get("oa"), dict) else {}
    for label, key in (("发起的 OA 审批", "submitted"), ("处理的 OA 审批", "executed")):
        items = oa.get(key) or []
        if items:
            sec2_lines.append(f"### {label}（{len(items)}）")
            for it in items:
                if isinstance(it, dict):
                    sec2_lines.append(f"- {it.get('title') or it.get('instanceId') or ''}（状态：{it.get('status') or it.get('result') or '-'}）")
    cals = dt.get("calendar") or []
    if cals:
        sec2_lines.append(f"### 日程（{len(cals)}）")
        for it in cals:
            if isinstance(it, dict):
                start_v = it.get("startIso") or it.get("start") or "-"
                end_v = it.get("endIso") or it.get("end") or "-"
                sec2_lines.append(f"- [{start_v} ~ {end_v}] {it.get('summary') or it.get('title') or ''}")
    todos = dt.get("todos") or []
    if todos:
        sec2_lines.append(f"### 待办（{len(todos)}）")
        for it in todos:
            if isinstance(it, dict):
                sec2_lines.append(f"- {it.get('subject') or it.get('title') or ''}（完成：{it.get('done')}）")
    reports = dt.get("recentReports") or []
    if reports:
        sec2_lines.append(f"### 近 3 日已发日志参考（用于排重，{len(reports)}）")
        for it in reports:
            if isinstance(it, dict):
                rep_time = it.get("createTimeIso") or it.get("createdAt") or it.get("date") or "-"
                sec2_lines.append(f"- [{rep_time}] {it.get('templateName') or '工作日志'}：{it.get('summary') or ''}")
    if len(sec2_lines) == 2:
        sec2_lines.append("（当日无钉钉明细记录）")
    sec2_lines.append("")

    # Section 3: Local Files
    lf = facts.get("localFiles") if isinstance(facts.get("localFiles"), dict) else {}
    sec3_lines = ["## 3. 电脑新建修改产出与仅查阅文件清单", ""]
    if lf.get("status") != "ok":
        sec3_lines.append(f"- 状态：`{lf.get('status')}` {lf.get('error') or ''}".strip())
    mod_files = lf.get("modifiedOrCreated") or []
    if mod_files:
        sec3_lines.append(f"### 实质新建/修改产出（{len(mod_files)}）")
        for it in mod_files:
            if isinstance(it, dict):
                line = f"- [{it.get('modifiedAt') or '-'}] `{it.get('path') or it.get('name') or ''}`（{it.get('sizeBytes', 0)} B）"
                sec3_lines.append(line)
                if it.get("snippet"):
                    snip = str(it["snippet"]).replace("\n", " ").strip()[:300]
                    sec3_lines.append(f"  - 摘要：{snip}")
    viewed_files = lf.get("viewedOnly") or []
    if viewed_files:
        sec3_lines.append(f"### 仅打开查阅文件（{len(viewed_files)}）")
        for it in viewed_files:
            if isinstance(it, dict):
                sec3_lines.append(f"- [{it.get('modifiedAt') or '-'}] `{it.get('path') or it.get('name') or ''}`")
    if len(sec3_lines) == 2:
        sec3_lines.append("（当日无本机文件变更记录）")
    sec3_lines.append("")

    # Section 4: Chrome
    ch = facts.get("chrome") if isinstance(facts.get("chrome"), dict) else {}
    sec4_lines = ["## 4. Chrome 分 Profile 浏览聚类与下载清单", ""]
    if ch.get("status") != "ok":
        sec4_lines.append(f"- 状态：`{ch.get('status')}` {ch.get('error') or ''}".strip())
    if ch.get("localOpsSystemVisits"):
        sec4_lines.append(f"- 本机运营系统页面访问次数：{ch.get('localOpsSystemVisits')}")
    visits = ch.get("visits") or []
    if visits:
        grouped: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for v in visits:
            if not isinstance(v, dict):
                continue
            prof = str(v.get("profile") or "Default")
            dom = str(v.get("domain") or "unknown")
            grouped.setdefault(prof, {}).setdefault(dom, []).append(v)
        for prof, dom_map in grouped.items():
            sec4_lines.append(f"### Profile · {prof}")
            for dom, items in sorted(dom_map.items(), key=lambda kv: sum(int(x.get("visitCount") or 1) for x in kv[1]), reverse=True):
                total_v = sum(int(x.get("visitCount") or 1) for x in items)
                sec4_lines.append(f"- **{dom}**（访问 {total_v} 次，页面 {len(items)} 个）")
                for it in items[:8]:
                    sec4_lines.append(f"  - [{it.get('lastVisitAt') or '-'}] {it.get('title') or it.get('url') or ''}（{it.get('visitCount', 1)}次） `{it.get('url') or ''}`")
    dls = ch.get("downloads") or []
    if dls:
        sec4_lines.append(f"### Chrome 下载清单（{len(dls)}）")
        for d in dls:
            if isinstance(d, dict):
                dl_size = d.get("sizeBytes") if d.get("sizeBytes") is not None else d.get("totalBytes", 0)
                sec4_lines.append(f"- [{d.get('startedAt') or '-'}] {d.get('fileName') or ''}（状态：{d.get('state') or '-'}，大小：{dl_size} B）")
    if len(sec4_lines) == 2:
        sec4_lines.append("（当日无 Chrome 浏览或下载记录）")
    sec4_lines.append("")

    # Section 5: Ops system + Git
    ops = facts.get("opsSystem") if isinstance(facts.get("opsSystem"), dict) else {}
    git = facts.get("git") if isinstance(facts.get("git"), dict) else {}
    sec5_lines = ["## 5. 运营系统操作与 Git 提交", ""]
    ops_actions = ops.get("executedActions") or []
    if ops_actions:
        sec5_lines.append(f"### 运营系统已执行动作（{len(ops_actions)}）")
        for act in ops_actions:
            if isinstance(act, dict):
                sec5_lines.append(f"- [{act.get('executedAt') or '-'}] `{act.get('actionKind') or ''}`：{act.get('title') or ''}")
    commits = git.get("commits") or []
    if commits:
        sec5_lines.append(f"### 外层仓库 Git 提交（{len(commits)}）")
        for c in commits:
            if isinstance(c, dict):
                sec5_lines.append(f"- [{c.get('committedAt') or '-'}] `{c.get('hash') or ''}` {c.get('subject') or ''}")
    pub_receipt = ops.get("publishedReceipt") or git.get("publishedReceipt")
    if isinstance(pub_receipt, dict) and pub_receipt:
        sec5_lines.append("### 最近生产发布回执（MAC-PUBLISHED.json）")
        restarted_list = pub_receipt.get("restarted")
        restarted_str = "、".join(str(x) for x in restarted_list) if isinstance(restarted_list, list) and restarted_list else "-"
        sec5_lines.append(
            f"- 状态：`{pub_receipt.get('status') or '-'}` · 提交：`{pub_receipt.get('commit') or '-'}` · "
            f"发布时间：{pub_receipt.get('publishedAt') or '-'} · 重启：{restarted_str}"
        )
        if pub_receipt.get("subject"):
            sec5_lines.append(f"- 提交说明：{pub_receipt.get('subject')}")
    if len(sec5_lines) == 2:
        sec5_lines.append("（当日无运营系统执行动作或 Git 提交记录）")
    sec5_lines.append("")

    sections = [
        "\n".join(header_lines),
        "\n".join(sec1_lines),
        "\n".join(sec2_lines),
        "\n".join(sec3_lines),
        "\n".join(sec4_lines),
        "\n".join(sec5_lines),
    ]
    full = "\n".join(sections).strip() + "\n"
    if len(full.encode("utf-8")) <= ARCHIVE_MAX_UTF8_BYTES:
        return full

    # Trim detail sections (4 -> 3 -> 2 -> 5 -> 1) cleanly on line boundaries to guarantee <= 450 KB
    note = "\n> （明细内容超过 450 KB 台账上限，已按行安全截断）\n"
    for idx in (4, 3, 2, 5, 1):
        excess = len(full.encode("utf-8")) - ARCHIVE_MAX_UTF8_BYTES
        if excess <= 0:
            break
        cur = sections[idx]
        cur_bytes = cur.encode("utf-8")
        target_bytes = max(256, len(cur_bytes) - excess - len(note.encode("utf-8")) - 64)
        if target_bytes < len(cur_bytes):
            cut = cur_bytes[:target_bytes].decode("utf-8", errors="ignore")
            nl = cut.rfind("\n")
            sections[idx] = (cut[:nl] if nl > 0 else cut) + note
            full = "\n".join(sections).strip() + "\n"

    # Hard byte safety clamp
    raw = full.encode("utf-8")
    if len(raw) > ARCHIVE_MAX_UTF8_BYTES:
        full = raw[: ARCHIVE_MAX_UTF8_BYTES - 32].decode("utf-8", errors="ignore").rstrip() + "\n"
    return full


def render_ai_chat_reply(
    facts: dict[str, Any],
    model_reply: str,
    *,
    archive_result: dict[str, Any] | None = None,
) -> str:
    """Render complete untruncated Markdown for native web AI Chat conversation."""
    dlabel = _date_label(facts)
    collected_at = str(facts.get("collectedAt") or datetime.now(SHANGHAI).isoformat(timespec="seconds"))
    status_map = facts.get("sourceStatus") if isinstance(facts.get("sourceStatus"), dict) else {}
    counts = facts.get("summaryCounts") if isinstance(facts.get("summaryCounts"), dict) else {}

    lines = [
        f"# 每日工作日志草稿（{dlabel}）",
        "",
        f"> **事实日期**：{dlabel} ｜ **采集时间**：{collected_at}（上海）",
        (
            f"> **四路采集摘要**：钉钉（消息 {counts.get('dingtalkMessages', 0)} / 备货群 {counts.get('dingtalkStockPlan', 0)} / "
            f"私聊 {counts.get('dingtalkDirectPeers', 0)} 人 / 文件 {counts.get('dingtalkFiles', 0)} / 文档 {counts.get('dingtalkDocs', 0)} / 审批 {counts.get('dingtalkOa', 0)}）"
            f" · 电脑文件（产出 {counts.get('localFilesModified', 0)} / 仅查阅 {counts.get('localFilesViewed', 0)}）"
            f" · Chrome（浏览 {counts.get('chromeVisits', 0)} / 下载 {counts.get('chromeDownloads', 0)}）"
            f" · 系统/Git（操作 {counts.get('opsActions', 0)} / 提交 {counts.get('gitCommits', 0)}）"
        ),
        (
            f"> **来源状态**：钉钉 `{status_map.get('dingtalk', 'unknown')}` ｜ 电脑文件 `{status_map.get('localFiles', 'unknown')}` ｜ "
            f"Chrome `{status_map.get('chrome', 'unknown')}` ｜ 运营系统 `{status_map.get('opsSystem', 'unknown')}`"
        ),
    ]

    alerts = [str(a).strip() for a in (facts.get("sourceAlerts") or []) if str(a).strip()]
    if alerts:
        lines.append("")
        lines.append("### ⚠️ 来源缺失提醒")
        for a in alerts:
            lines.append(f"- {a if a.startswith('⚠️') else f'⚠️ {a}'}")

    body = (model_reply or "").strip() or "（无模型日志正文）"
    lines.append("")
    lines.append(body)

    if archive_result is not None:
        lines.append("")
        lines.append("---")
        if archive_result.get("ok") is True and archive_result.get("relativePath"):
            rel_path = str(archive_result["relativePath"]).strip()
            lines.append(f"📁 **完整痕迹台账已归档本机**：`{rel_path}`")
        else:
            err = str(archive_result.get("error") or archive_result.get("message") or "未知错误").strip()
            lines.append(f"⚠️ **本机台账落盘失败**：{err}")

    return "\n".join(lines).strip()


def render_dingtalk_reply(
    facts: dict[str, Any],
    model_reply: str,
    *,
    archive_result: dict[str, Any] | None = None,
    ai_chat_delivered: bool = False,
) -> str:
    """Render DingTalk 1:1 DM reply strictly <= 2,700 chars with pinned alerts & truthful archive status."""
    dlabel = _date_label(facts)
    now_hm = datetime.now(SHANGHAI).strftime("%H:%M")
    counts = facts.get("summaryCounts") if isinstance(facts.get("summaryCounts"), dict) else {}
    dt_cnt = (
        int(counts.get("dingtalkMessages", 0))
        + int(counts.get("dingtalkStockPlan", 0))
        + int(counts.get("dingtalkFiles", 0))
        + int(counts.get("dingtalkDocs", 0))
        + int(counts.get("dingtalkOa", 0))
    )
    file_cnt = int(counts.get("localFilesModified", 0)) + int(counts.get("localFilesViewed", 0))
    chrome_cnt = int(counts.get("chromeVisits", 0)) + int(counts.get("chromeDownloads", 0))
    sys_cnt = int(counts.get("opsActions", 0)) + int(counts.get("gitCommits", 0))

    header = dingtalk.defuse(
        f"【每日工作日志草稿 · {dlabel}】\n"
        f"复核时间：{now_hm}（上海） | 钉钉 {dt_cnt} · 文件 {file_cnt} · Chrome {chrome_cnt} · 系统/Git {sys_cnt}"
    )

    alerts = [str(a).strip() for a in (facts.get("sourceAlerts") or []) if str(a).strip()]
    alerts_block = ""
    if alerts:
        alert_lines = ["⚠️ 未读到来源提醒："]
        for a in alerts[:6]:
            alert_lines.append(a if a.startswith("⚠️") else f"⚠️ {a}")
        alerts_block = dingtalk.defuse("\n".join(alert_lines))
        if len(alerts_block) > 520:
            alerts_block = alerts_block[:515].rstrip() + "…"

    footer_lines: list[str] = []
    if archive_result is not None:
        if archive_result.get("ok") is True and archive_result.get("relativePath"):
            rel_path = str(archive_result["relativePath"]).strip()[:220]
            footer_lines.append(dingtalk.defuse(f"📁 完整痕迹台账已归档本机：{rel_path}"))
        else:
            err = str(archive_result.get("error") or archive_result.get("message") or "未知错误").strip()[:160]
            footer_lines.append(dingtalk.defuse(f"⚠️ 本机台账落盘失败：{err}"))
    if ai_chat_delivered:
        footer_lines.append("💬 完整内容已同步至系统 AI 对话")
    footer = "\n".join(footer_lines)

    body = dingtalk.defuse((model_reply or "").strip())
    cut_suffix = "\n…（日志草稿过长已精简，完整内容见本机归档台账）"

    non_body_parts = [p for p in (header, alerts_block, footer) if p]
    # Exact separator cost for "\n\n".join(parts) when body is present
    sep_cost = 2 * len(non_body_parts)
    body_budget = DINGTALK_MAX_REPLY_CHARS - sum(len(p) for p in non_body_parts) - sep_cost

    if body and body_budget <= 0:
        body = ""
    elif len(body) > body_budget:
        if body_budget <= len(cut_suffix):
            body = body[: max(0, body_budget)].rstrip()
        else:
            room = body_budget - len(cut_suffix)
            head = body[:room]
            nl = head.rfind("\n")
            body = (head[:nl] if nl > room // 2 else head).rstrip() + cut_suffix

    parts = [header]
    if alerts_block:
        parts.append(alerts_block)
    if body:
        parts.append(body)
    if footer:
        parts.append(footer)

    return "\n\n".join(parts)
