"""Read the local Git mirror and registered development worktrees. No fetch or checkout."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from datetime import datetime, timedelta, timezone

from .board_plan import BRANCH, DIRECTORY, FILE, MAX_PLAN, MAX_TASK, fingerprint, parse_plan, validate_task

SHA = re.compile("[a-f0-9]{40}")
MAX_FILES = 5000
MAX_BYTES = 24 * 1024 * 1024


def safe_read(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("无效文件类型")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("文件超限")
        return data


class BoardSource:
    def __init__(self, repo: Path, receipt: Path | None):
        self.repo = repo
        self.receipt = receipt
        self.deadline = time.monotonic() + 5
        self.warnings = []
        self.bytes = 0
        self.inspected = 0
        self.origin = self.git("rev-parse", "--verify", "refs/remotes/origin/main").decode().strip()
        if not SHA.fullmatch(self.origin):
            raise ValueError("主线不可用")

    def git(self, *args, payload=b""):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("看板读取超时")
        return subprocess.run(
            ["git", "--no-pager", "--no-replace-objects", "-C", str(self.repo), *args],
            input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True, timeout=left, env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
                                          "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1",
                                          "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
                                          "GIT_CONFIG_GLOBAL": os.devnull},
        ).stdout

    def tree(self, commit):
        entries = {}
        for line in self.git("ls-tree", "-rlz", commit, "--", DIRECTORY).split(b"\0"):
            if not line:
                continue
            meta, name = line.split(b"\t", 1)
            name = name.decode("utf-8", "replace")
            mode, kind, sha, size = meta.split()
            if not FILE.fullmatch(name) or mode != b"100644" or kind != b"blob":
                self.warnings.append("看板目录存在异常文件，已忽略")
                continue
            if int(size) > (MAX_PLAN if name.endswith(".md") else MAX_TASK):
                self.warnings.append(f"{name} 超过读取上限")
                continue
            entries[name] = (sha.decode(), int(size))
            if len(entries) > MAX_FILES:
                raise ValueError("看板文件过多")
        return entries

    def committed(self, tree):
        self.bytes = sum(size for _, size in tree.values())
        if self.bytes > MAX_BYTES:
            raise ValueError("看板超限")
        data = self.git("cat-file", "--batch", payload=b"".join((sha + "\n").encode() for sha, _ in tree.values()))
        offset = 0
        result = {}
        for name, (sha, size) in tree.items():
            header = f"{sha} blob {size}\n".encode()
            if not data.startswith(header, offset):
                raise ValueError("Git 对象不完整")
            offset += len(header)
            result[name] = data[offset:offset + size]
            offset += size + 1
        return result

    def last_changes(self):
        changes = {}
        commit = None
        for line in self.git("log", "--format=@%H", "--name-only", "-n", str(MAX_FILES),
                             self.origin, "--", DIRECTORY).decode("utf-8", "replace").splitlines():
            if line.startswith("@") and SHA.fullmatch(line[1:]):
                commit = line[1:]
            elif FILE.fullmatch(line):
                changes.setdefault(line, commit)
        return changes

    def release(self):
        try:
            receipt = json.loads(safe_read(self.receipt, 65536)) if self.receipt else {}
            if (not isinstance(receipt, dict) or receipt.get("status") != "deployed_and_ready"
                    or not SHA.fullmatch(str(receipt.get("commit"))) or receipt.get("restartSkipped")):
                raise ValueError()
            stamp = datetime.fromisoformat(receipt["publishedAt"].replace("Z", "+00:00"))
            if not stamp.tzinfo:
                raise ValueError()
            sha = receipt["commit"]
            self.git("merge-base", "--is-ancestor", sha, self.origin)
            return {"commit": sha, "at": stamp.isoformat()}, self.tree(sha)
        except (KeyError, AttributeError, OSError, TypeError, ValueError, subprocess.CalledProcessError):
            self.warnings.append("发布回执缺失、未完整重启或与主线不符，暂停判断上线状态")
            return None, {}

    def check_coverage(self):
        # Inspect only the recent first-parent integration history since the board appeared.
        # No commit message bodies are read or returned.
        marker = "backend/access_control/board_source.py"
        start = self.git("log", "-1", "--diff-filter=A", "--format=%H", self.origin, "--", marker).decode().strip()
        if not SHA.fullmatch(start):
            return
        lines = self.git("log", "--first-parent", "--diff-merges=first-parent", "--format=@%H",
                         "--name-only", "-n", "30", f"{start}..{self.origin}", "--",
                         DIRECTORY, "app", "backend", "lib", "worker", "tools").decode("utf-8", "replace")
        commits = {}
        current = None
        for line in lines.splitlines():
            if line.startswith("@") and SHA.fullmatch(line[1:]):
                current = line[1:]
                commits[current] = set()
            elif current and line:
                if line.startswith(DIRECTORY + "/"):
                    commits[current].add("board")
                else:
                    commits[current].add("code")
        for sha, flags in commits.items():
            if flags == {"code"}:
                self.warnings.append(f"主线 {sha[:8]} 有代码改动，未同次更新看板，请核对关联任务")

    def worktrees(self):
        records = self.git("worktree", "list", "--porcelain", "-z").split(b"\0\0")
        if len(records) > 129:
            raise ValueError("工作树过多")
        for record in records:
            fields = dict(field.split(" ", 1) for field in record.decode("utf-8", "replace").split("\0") if " " in field)
            branch = fields.get("branch", "").removeprefix("refs/heads/")
            if BRANCH.fullmatch(branch) and "worktree" in fields:
                yield branch, Path(fields["worktree"]), fields["HEAD"]

    def local(self, branch, root, files):
        board = root / DIRECTORY
        if not board.is_dir():
            return
        if board.resolve() != board or root.resolve() != root:
            self.warnings.append(f"{branch} 的看板路径异常")
            return
        for folder in board.iterdir():
            if time.monotonic() > self.deadline:
                raise TimeoutError("工作树扫描超时")
            if folder.is_symlink() or not folder.is_dir():
                continue
            for path in folder.iterdir():
                self.inspected += 1
                if self.inspected > 40000 or time.monotonic() > self.deadline:
                    raise TimeoutError("工作树扫描超限")
                name = path.relative_to(root).as_posix()
                if not FILE.fullmatch(name):
                    continue
                try:
                    if path.name == "plan.md" and name in files:
                        continue  # The merged plan is authoritative across older trees.
                    data = safe_read(path, MAX_PLAN if path.name == "plan.md" else MAX_TASK)
                    if files.get(name) == data:
                        continue
                    if path.name != "plan.md":
                        record = json.loads(data)
                        if not isinstance(record, dict) or record.get("branch") != branch:
                            continue
                    self.bytes += len(data)
                    if self.bytes > MAX_BYTES or time.monotonic() > self.deadline:
                        raise TimeoutError("工作树扫描超限")
                    yield name, data
                except (OSError, ValueError):
                    self.warnings.append(f"{branch} 的 {name} 无法读取")

    def read(self):
        tree = self.tree(self.origin)
        files = self.committed(tree)
        changes = self.last_changes()
        self.check_coverage()
        release, published = self.release()
        pending = {}
        candidates = {}
        collisions = set()
        missing = []
        for branch, root, head in self.worktrees():
            if not root.is_dir():
                continue
            linked = False
            try:
                local_files = list(self.local(branch, root, files))
            except (FileNotFoundError, PermissionError):
                self.warnings.append(f"{branch} 工作树不可读，请刷新后核对")
                continue
            for name, raw in local_files:
                linked = True
                if name in candidates and candidates[name] != raw:
                    collisions.add(name)
                    continue
                candidates[name] = raw
                pending[name] = branch
            if not linked:
                missing.append((branch, head))
        for name in collisions:
            self.warnings.append(f"{name} 多个工作树存在不同版本，暂不覆盖主线")
            candidates.pop(name)
            pending.pop(name)
        files.update(candidates)
        if len(files) > MAX_FILES:
            raise ValueError("看板文件过多")
        plans = {}
        linked_branches = set()
        for name, raw in sorted(files.items()):
            plan, filename = FILE.fullmatch(name).groups()
            if filename != "plan.md":
                continue
            try:
                title, steps, body = parse_plan(raw)
            except ValueError:
                self.warnings.append(f"{plan} 方案解析失败，请检查标题、阶段和编码")
                continue
            cards = {key: {"id": key, "title": label, "state": "todo"} for key, label in steps.items()}
            plans[plan] = {"id": plan, "title": title, "body": body, "steps": steps, "cards": cards}
        for name, raw in sorted(files.items()):
            plan, filename = FILE.fullmatch(name).groups()
            if filename == "plan.md":
                continue
            if plan not in plans:
                self.warnings.append(f"{plan} 缺少有效方案")
                continue
            key = filename[:-5]
            current = plans[plan]
            try:
                card = json.loads(raw)
                validate_task(card, key, current["steps"])
            except (ValueError, TypeError):
                self.warnings.append(f"{name} 内容与阶段不符，请复核")
                continue
            if card["state"] in ("doing", "ready") and name in pending:
                if datetime.now(timezone.utc) - datetime.fromisoformat(card["updated"]) > timedelta(days=3):
                    self.warnings.append(f"{plan}/{key} 超过 3 天未更新，请核对进度")
            if name not in pending and card["state"] == "doing":
                self.warnings.append(f"{plan}/{key} 已进入主线但仍在施工，请核对是否漏更新")
            linked_branches.add(card["branch"])
            card["id"] = key
            if name not in pending:
                commit = changes.get(name)
                card["commit"] = commit
                if card["state"] == "ready":
                    card["state"] = "merged"
                    if not commit:
                        self.warnings.append(f"{plan}/{key} 超出提交追溯窗口")
                    elif card["delivery"] == "docs":
                        card["state"] = "done"
                    elif published.get(name) == tree[name]:
                        card["state"] = "published"
                        card["version"] = fingerprint(f"{plan}/{key}/{commit}/{tree[name][0]}")
            if key.startswith("issue-") and len(current["cards"]) >= len(current["steps"]) + 30:
                self.warnings.append(f"{plan} 问题卡超限，请拆分方案")
                continue
            current["cards"][key] = card

        merged = set(self.git("branch", "--merged", self.origin, "--format=%(refname:short)",
                              "--list", "codex/*").decode().splitlines())
        for branch, head in missing:
            if branch in linked_branches or (branch in merged and head != self.origin):
                continue
            self.warnings.append(f"{branch} 尚未关联正式方案")
            key = "draft:" + branch
            plans[key] = {"id": key, "title": branch, "body": "", "steps": {},
                          "cards": {"01": {"id": "01", "state": "draft", "title": "待补方案", "branch": branch}}}
        result = []
        for plan in plans.values():
            if plan["steps"] and all(c["state"] == "todo" for c in plan["cards"].values()):
                self.warnings.append(f'{plan["id"]} 未关联开工分支')
            del plan["steps"]
            plan["cards"] = list(plan["cards"].values())
            result.append(plan)
        return {"plans": result, "origin": self.origin, "release": release,
                "warnings": list(dict.fromkeys(self.warnings))[:30]}
