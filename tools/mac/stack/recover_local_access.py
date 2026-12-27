#!/usr/bin/env python3
"""Emergency recovery helper for the local 3000 portal (TERUISI_PROXY_HEADER_GUARD).

Sets only TERUISI_PROXY_HEADER_GUARD=off in .dev.vars (or an explicit --env-file
for isolated rehearsal) and restarts the frontend service via mac_control.py.
Never edits code, never republishes, and never prints other .dev.vars values.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stack_layout  # noqa: E402

GUARD_ENV_KEY = "TERUISI_PROXY_HEADER_GUARD"
GUARD_LINE_RE = re.compile(r"^([ \t]*(?:export[ \t]+)?)" + re.escape(GUARD_ENV_KEY) + r"[ \t]*=.*$")
KNOWN_MODES = frozenset({"off", "observe", "enforce"})


def _strip_inline_comment(raw: str) -> str:
    quote: str | None = None
    for idx, ch in enumerate(raw):
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "#":
            return raw[:idx]
    return raw


def _describe_mode(raw: str | None) -> str:
    if raw is None:
        return "未设置"
    cleaned = _strip_inline_comment(raw).strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    normalized = cleaned.lower()
    if normalized == "":
        return "空"
    if normalized in KNOWN_MODES:
        return normalized
    return "其他值"


def _split_line_ending(line: str) -> tuple[str, str]:
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    if line.endswith("\r"):
        return line[:-1], "\r"
    return line, ""


def plan_guard_off(content: str) -> tuple[str, list[str], bool]:
    """Return (updated_content, previous_mode_labels, changed).

    Preserves every unrelated line, comment, blank line, and line ending verbatim.
    If the key appears multiple times, every occurrence is updated to off so no
    later line can re-enable observe/enforce.
    """
    bom = "\ufeff" if content.startswith("\ufeff") else ""
    body_content = content[1:] if bom else content
    if not body_content:
        return f"{bom}{GUARD_ENV_KEY}=off\n", [], True

    lines = body_content.splitlines(keepends=True)
    dominant_eol = "\r\n" if any(line.endswith("\r\n") for line in lines) else "\n"
    updated: list[str] = []
    previous_labels: list[str] = []
    changed = False
    found = False

    for line in lines:
        body, eol = _split_line_ending(line)
        match = GUARD_LINE_RE.match(body)
        if not match:
            updated.append(line)
            continue
        found = True
        raw_value = body.split("=", 1)[1]
        previous_labels.append(_describe_mode(raw_value))
        replacement = f"{match.group(1)}{GUARD_ENV_KEY}=off{eol}"
        if replacement != line:
            changed = True
        updated.append(replacement)

    if not found:
        last_body, last_eol = _split_line_ending(updated[-1])
        if last_eol == "":
            updated[-1] = last_body + dominant_eol
        updated.append(f"{GUARD_ENV_KEY}=off{dominant_eol}")
        changed = True

    return bom + "".join(updated), previous_labels, changed


def write_env_file_atomic(path: Path, content: str) -> None:
    """Atomically replace env file with strict 0o600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".dev-vars-recover-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def print_banner(env_file: Path, dry_run: bool, skip_restart: bool) -> None:
    print("=== TERUISI 3000 本机访问应急恢复 ===", flush=True)
    print(f"目标配置文件：{env_file}", flush=True)
    print(f"将执行操作：仅将环境变量 {GUARD_ENV_KEY} 设为 off", flush=True)
    if skip_restart:
        print("重启操作：已按参数跳过重启前端服务", flush=True)
    else:
        print("重启操作：仅重启前端服务（3000 Worker），不改代码、不重新发布", flush=True)
    if dry_run:
        print("模式：演练（--dry-run），不会写入文件，也不会重启任何服务", flush=True)
    print("----------------------------------------", flush=True)


def run_recovery(
    *,
    env_file: Path,
    dry_run: bool,
    skip_restart: bool,
    restart_cmd: list[str] | None,
    assume_yes: bool,
    require_running_copy: bool,
    layout: stack_layout.Layout,
) -> int:
    started = time.monotonic()
    print_banner(env_file, dry_run=dry_run, skip_restart=skip_restart)

    if require_running_copy and not dry_run:
        layout.require_running_copy()

    if not assume_yes and not dry_run and sys.stdin.isatty():
        try:
            input("按回车键继续恢复，或按 Ctrl+C 取消：")
        except (EOFError, KeyboardInterrupt):
            print("\n已取消恢复，未修改任何文件或服务。", flush=True)
            return 130

    if env_file.is_symlink():
        print(f"错误：配置文件 {env_file} 是符号链接，已拒绝修改。", file=sys.stderr, flush=True)
        return 2

    if env_file.is_file():
        original = env_file.read_text(encoding="utf-8")
        updated, previous_labels, changed = plan_guard_off(original)
        prev_desc = "、".join(previous_labels) if previous_labels else "未设置"
    else:
        print(f"错误：未找到配置文件 {env_file}，已拒绝新建（请先核对运行目录）。", file=sys.stderr, flush=True)
        return 2

    if dry_run:
        action = "写入改为 off" if changed else "保持 off（无需修改）"
        print(f"演练结果：{GUARD_ENV_KEY} 当前为 [{prev_desc}]，实际运行时将{action}。", flush=True)
        elapsed = time.monotonic() - started
        print(f"演练完成（未修改文件、未重启服务），用时 {elapsed:.2f} 秒。", flush=True)
        return 0

    if changed:
        write_env_file_atomic(env_file, updated)
        print(f"已更新配置：{GUARD_ENV_KEY} [{prev_desc}] -> off", flush=True)
    else:
        print(f"配置无需变更：{GUARD_ENV_KEY} 当前已是 off", flush=True)

    if skip_restart:
        elapsed = time.monotonic() - started
        print(f"已完成配置更新（未重启前端服务），用时 {elapsed:.2f} 秒。", flush=True)
        return 0

    cmd = restart_cmd or [str(layout.venv_python), str(layout.script("mac_control.py")), "restart"]
    print("正在重启前端服务以加载最新开关 ...", flush=True)
    try:
        res = subprocess.run(cmd, cwd=str(layout.app_root), check=False)
    except OSError as exc:
        elapsed = time.monotonic() - started
        print(f"错误：无法启动前端重启命令（{type(exc).__name__}），用时 {elapsed:.2f} 秒。", file=sys.stderr, flush=True)
        print("回退提示：若双击脚本无法恢复，请回到上一个已发布提交并走正常发布入口。", file=sys.stderr, flush=True)
        return 1

    elapsed = time.monotonic() - started
    if res.returncode != 0:
        print(f"错误：前端重启返回非零退出码 {res.returncode}（配置已设为 off），用时 {elapsed:.2f} 秒。", file=sys.stderr, flush=True)
        print("回退提示：请检查服务锁/5791 是否忙碌；若仍无法访问，请回到上一个已发布提交并走正常发布入口。", file=sys.stderr, flush=True)
        return res.returncode

    print(f"恢复完成：{GUARD_ENV_KEY}=off 已生效并完成前端重启，用时 {elapsed:.2f} 秒。", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="将 TERUISI_PROXY_HEADER_GUARD 设为 off 并重启前端服务")
    parser.add_argument("--env-file", type=Path, default=None, help="指定要修改的配置文件路径（默认运行副本的 .dev.vars）")
    parser.add_argument("--dry-run", action="store_true", help="仅演练并显示计划动作，不修改文件、不重启服务")
    parser.add_argument("--skip-restart", action="store_true", help="仅修改配置文件，不重启前端服务（用于隔离演练）")
    parser.add_argument("--yes", action="store_true", help="跳过回车确认")
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    layout = stack_layout.load()
    custom_env_file = args.env_file is not None
    # Use os.path.abspath (not Path.resolve) so a trailing symlink is preserved
    # and caught by run_recovery()'s env_file.is_symlink() guard.
    env_file = Path(os.path.abspath(args.env_file.expanduser())) if custom_env_file else (layout.app_root / ".dev.vars")
    return run_recovery(
        env_file=env_file,
        dry_run=args.dry_run,
        skip_restart=args.skip_restart,
        restart_cmd=None,
        assume_yes=args.yes,
        require_running_copy=not custom_env_file,
        layout=layout,
    )


if __name__ == "__main__":
    raise SystemExit(main())
