"""Checks a recognition prompt must pass before it can be activated.

The system appends the allowed list, the product text, the price rules and the output contract to
every prompt, so a body that carries its own copy of them can only contradict it.
"""
from __future__ import annotations

import re

# "1. 名称：判据" or "- 名称：判据": the subcategories a body gives criteria for.
CRITERION = re.compile(r"^\s*(?:\d{1,2}[.、．]|[-•*])\s*([^：:，。；\n]{2,20})[：:]", re.MULTILINE)
OPEN_ENDS = ("，", "、", "：", ":", "（", "(", "“", "；")


def prompt_issues(body: str, segments: list[str]) -> list[str]:
    issues = []
    if re.search(r"[{}]|```", body):
        issues.append("正文含有花括号或代码围栏：占位符不会被替换，输出格式由系统统一追加")
    missing = [segment for segment in segments if segment not in body]
    if missing:
        issues.append("正文没有提到这些允许的细分品类：" + "、".join(missing[:10]))
    criteria = {name.strip() for name in CRITERION.findall(body)}
    unknown = sorted(criteria - set(segments))
    # One or two labelled general rules are fine; a list of other subcategories is another category's prompt.
    if len(unknown) > 2:
        issues.append("正文给出了不在允许列表里的品类判据：" + "、".join(unknown[:10]))
    if body.rstrip().endswith(OPEN_ENDS) or body.count("“") != body.count("”"):
        issues.append("正文结尾不完整或引号不成对，可能被截断")
    return issues
