"""Manage development cards in a task worktree. Never commits, publishes or accepts."""
from __future__ import annotations

import argparse
import fcntl
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from access_control.board_plan import (  # noqa: E402
    BRANCH, DIRECTORY, KEY, MAX_ISSUES, MAX_PLAN, MAX_TASK, TASK, now, parse_plan, validate_task,
)


def git(*args):
    return subprocess.check_output(["git", "-C", ROOT, *args], text=True, timeout=10).strip()


def source(path, limit):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError("文件缺失、超限或为符号链接")
    return path.read_bytes()


def save(path, data):
    if path.is_symlink():
        raise ValueError("拒绝写入符号链接")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    Path(tmp.name).replace(path)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("list", help="查看本工作树方案编号和阶段")
    subs.add_parser("check", help="提交前核对当前分支的交付记录")
    for name in ("plan", "start", "block", "ready", "issue"):
        sub = subs.add_parser(name)
        sub.add_argument("plan")
        if name == "plan":
            src = sub.add_mutually_exclusive_group(required=True)
            src.add_argument("--file", type=Path, help="已定稿、可提交的 Markdown")
            src.add_argument("--title", help="新方案标题，未提供阶段时自动创建单任务")
            sub.add_argument("--step", action="append", default=[], help="按交付顺序重复传入阶段名")
            continue
        sub.add_argument("step", help="两位阶段号或 issue-问题编号")
        if name == "issue":
            sub.add_argument("--parent", required=True)
            sub.add_argument("--title", required=True)
        if name in ("start", "issue"):
            sub.add_argument("--owner", required=True)
        if name == "block":
            sub.add_argument("--reason", required=True)
        if name == "ready":
            sub.add_argument("--docs-only", action="store_true")
    return parser.parse_args()


def inspect(root, branch, check):
    count = 0
    pending = []
    bound = []
    docs_only = False
    for path in sorted(root.glob("*/plan.md")):
        if path.parent.is_symlink() or not re.fullmatch(KEY, path.parent.name):
            raise ValueError("非法方案目录")
        title, steps, _ = parse_plan(source(path, MAX_PLAN))
        if not check:
            print(path.parent.name, title)
        issues = {}
        for card in sorted(path.parent.glob("*.json")):
            if not re.fullmatch(TASK, card.stem):
                raise ValueError("非法任务文件")
            record = json.loads(source(card, MAX_TASK))
            validate_task(record, card.stem, steps)
            if record["branch"] == branch:
                count += 1
                bound.extend([str(item.relative_to(ROOT)) for item in (path, card)])
                docs_only |= record["delivery"] == "docs"
                if record["state"] != "ready":
                    pending.append(f"{path.parent.name}/{card.stem}")
            if card.stem.startswith("issue-"):
                issues[card.stem] = record["title"]
        if not check:
            for key, name in {**steps, **issues}.items():
                print(f"  {key} {name}")
    if check:
        if pending:
            raise ValueError("尚未就绪：" + "、".join(pending))
        if not count:
            raise ValueError("当前分支没有关联任务，请先登记方案并开工")
        tracked = set(git("ls-files", "--", DIRECTORY).splitlines())
        changed = set(git("diff", "--name-only", "--", DIRECTORY).splitlines())
        if not set(bound) <= tracked or changed.intersection(bound):
            raise ValueError("请将本次方案和卡片一起暂存后再核对")
        if docs_only:
            base = git("merge-base", "origin/main", "HEAD")
            names = git("-c", "core.quotepath=false", "diff", "--cached", "--name-only", base).splitlines()
            if any(not (name.startswith("docs/") or name.endswith(".md")) for name in names):
                raise ValueError("含应用改动，不要使用 --docs-only")
        print(f"{branch} 已登记 {count} 项待合并任务")


def main():
    args = arguments()
    branch = git("branch", "--show-current")
    root = ROOT / DIRECTORY
    if root.is_symlink() or root.parent.is_symlink():
        raise ValueError("看板目录不允许使用符号链接")
    if args.action in ("check", "list"):
        inspect(root, branch, args.action == "check")
        return
    if not BRANCH.fullmatch(branch) or Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() == ROOT / ".git":
        raise ValueError("仅在独立 codex/* 工作树更新看板")
    if not re.fullmatch(KEY, args.plan):
        raise ValueError("方案编号使用 1–60 位小写字母、数字和连字符")
    folder = root / args.plan
    if folder.is_symlink():
        raise ValueError("拒绝方案目录链接")
    plan = folder / "plan.md"
    lock = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")) / "dev-board.lock"
    with lock.open("a") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        if args.action == "plan":
            if args.file:
                if args.step:
                    raise ValueError("从文件开卡时由原文确定阶段")
                raw = source(args.file, MAX_PLAN)
            else:
                if any(not item.isprintable() or not item.strip() for item in [args.title, *args.step]):
                    raise ValueError("请填写单行方案标题和阶段名")
                raw = ("# " + args.title + "\n" + "".join(
                    f"\n## 阶段{i} · {label}\n" for i, label in enumerate(args.step, 1)
                )).encode()
            title, steps, _ = parse_plan(raw)
            if plan.exists():
                if source(plan, MAX_PLAN) != raw:
                    raise ValueError("方案编号已使用，不覆盖原文")
            else:
                for location in git("worktree", "list", "--porcelain", "-z").split("\0"):
                    if location.startswith("worktree "):
                        other = Path(location[9:]) / plan.relative_to(ROOT)
                        if other != plan and other.is_file():
                            raise ValueError("其他工作树已有同编号方案，请先查重并复用")
                if git("ls-tree", "origin/main", "--", str(plan.relative_to(ROOT))):
                    raise ValueError("主线已有同编号方案，请基于最新主线继续")
                folder.mkdir(parents=True, exist_ok=True)
                save(plan, raw)
            print(args.plan, title, steps)
            return
        _, steps, _ = parse_plan(source(plan, MAX_PLAN))
        if not re.fullmatch(TASK, args.step):
            raise ValueError("请输入两位阶段号或 issue-问题编号")
        path = folder / (args.step + ".json")
        record = None
        if path.exists():
            record = json.loads(source(path, MAX_TASK))
            validate_task(record, args.step, steps)
        if args.action == "issue":
            if not args.step.startswith("issue-") or args.parent not in steps:
                raise ValueError("必须用 issue-问题编号，并指定所属阶段")
            if record:
                if (record["title"], record["parent"]) != (args.title, args.parent):
                    raise ValueError("问题编号已占用")
                print("问题已登记", args.step)
                return
            if len(list(folder.glob("issue-*.json"))) >= MAX_ISSUES:
                raise ValueError("每份方案最多 30 个关联问题")
            record = dict(title=args.title, parent=args.parent)
        elif args.action == "start":
            if not record:
                if args.step not in steps:
                    raise ValueError("方案中没有该阶段")
                record = dict(title=steps[args.step], parent="")
            elif record["branch"] == branch and record["state"] == "ready":
                raise ValueError("已就绪，需要返工请在新分支开工")
        elif not record or record["branch"] != branch:
            raise ValueError("请先在当前分支 start")
        state = {"start": "doing", "issue": "doing", "block": "blocked", "ready": "ready"}[args.action]
        if state == "ready" and record.get("state") == "blocked":
            raise ValueError("请先 start 恢复施工")
        updated = dict(record, branch=branch, owner=getattr(args, "owner", record.get("owner")),
                       reason=getattr(args, "reason", ""), state=state,
                       delivery="docs" if getattr(args, "docs_only", False) else "app")
        if updated != record:
            updated["updated"] = now()
            validate_task(updated, args.step, steps)
            save(path, (json.dumps(updated, ensure_ascii=False, indent=2) + "\n").encode())
        print(args.plan, args.step, state, branch)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
