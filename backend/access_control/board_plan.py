"""Versioned engineering documents, shared by the CLI and the Django reader."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

DIRECTORY = "docs/dev-board"
KEY = r"[a-z0-9][a-z0-9-]{0,59}"
TASK = rf"(?:[0-9]{{2}}|issue-{KEY})"
FILE = re.compile(rf"^{DIRECTORY}/({KEY})/(plan\.md|{TASK}\.json)$")
BRANCH = re.compile(r"codex/[a-zA-Z0-9._/\-\u4e00-\u9fff]{1,155}")
MAX_PLAN = 96 * 1024
MAX_TASK = 8192
MAX_STEPS = 50
MAX_ISSUES = 30


def text(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
        raise ValueError("字段为空、过长或含控制字符")
    return value.strip()


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def parse_plan(raw):
    if len(raw) > MAX_PLAN:
        raise ValueError("方案超过 96 KiB")
    body = raw.decode("utf-8-sig").strip()
    # Do not interpret sample snippets in code blocks as tasks.
    source = re.sub(r"(?ms)^ {0,3}(\x60{3,}|~{3,})[^\n]*\n.*?^ {0,3}\1[ \t]*$", "", body)
    heading = re.search(r"(?m)^# +(.+)$", source)
    if not heading:
        raise ValueError("方案必须有一级标题")
    title = text(heading[1].strip(), 120)
    number = r"[一二三四五六七八九十百0-9]+"
    headings = re.findall(r"(?m)^#{2,4} +(.+)$", source)
    phases = [h for h in headings if re.match(rf"^(?:第?{number}阶段|阶段 *{number})", h)]
    if not phases:
        phases = re.findall(rf"(?m)^\| *\**(?:阶段 *{number}|第?{number}阶段)[^|\n]*\| *([^|\n]+)\|", source)
    if not phases:
        phases = re.findall(r"(?m)^[-*] +\[[ xX]\] +(.+)$", source)
    if not phases:
        phases = re.findall(r"(?m)^## +(.+)$", source) or [title]
    steps = [text(h.strip().strip("*").strip(), 150) for h in phases]
    if len(set(steps)) != len(steps) or len(steps) > MAX_STEPS:
        raise ValueError("阶段标题不得重复，最多 50 项")
    return title, {f"{i:02d}": h for i, h in enumerate(steps, 1)}, body


def validate_task(record, key, steps):
    if not isinstance(record, dict) or set(record) != {
        "title", "owner", "branch", "state", "reason", "updated", "delivery", "parent"
    }:
        raise ValueError("任务字段不完整")
    text(record["title"], 150)
    text(record["owner"], 40)
    if not BRANCH.fullmatch(text(record["branch"], 161)):
        raise ValueError("无效分支")
    if record["delivery"] not in ("app", "docs") or record["state"] not in ("doing", "blocked", "ready"):
        raise ValueError("无效状态或交付类型")
    if record["state"] == "blocked":
        text(record["reason"], 300)
    elif record["reason"] != "":
        raise ValueError("非阻塞任务不能保留阻塞原因")
    if not datetime.fromisoformat(text(record["updated"], 40)).tzinfo:
        raise ValueError("缺少时区")
    if key.startswith("issue-"):
        if record["parent"] not in steps:
            raise ValueError("关联阶段不存在")
    elif steps.get(key) != record["title"] or record["parent"] != "":
        raise ValueError("阶段标题已变更，请核对阶段编号和历史记录")
