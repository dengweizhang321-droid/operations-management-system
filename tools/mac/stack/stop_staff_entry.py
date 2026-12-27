#!/usr/bin/env python3
"""Stop only the isolated staff entry gateway and staff worker (ports 8443 / 3100).

Never touches the main 3000 worker, Django services, PostgreSQL, or 5791-5793 helpers.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stack_layout  # noqa: E402
import stack_process  # noqa: E402


def _stop_owned_by_record(record: dict, marker: str) -> bool:
    pid = int(record.get("pid") or 0)
    if pid <= 1:
        return False
    cmd = stack_process.command_line(pid)
    if not cmd or marker not in cmd:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    return stack_process.wait_until(lambda: not stack_process.command_line(pid), 10.0)


def stop_staff_entry(layout: stack_layout.Layout | None = None) -> dict[str, bool]:
    layout = layout or stack_layout.load()
    pid_file = layout.runtime_dir / "staff-entry.pids.json"
    result = {"gatewayStopped": False, "entryStopped": False}
    if not pid_file.is_file():
        return result
    try:
        records = json.loads(pid_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return result
    if isinstance(records.get("gateway"), dict):
        result["gatewayStopped"] = _stop_owned_by_record(records["gateway"], "staff_gateway.mjs")
    if isinstance(records.get("entry"), dict):
        result["entryStopped"] = _stop_owned_by_record(records["entry"], "staff-entry")
    try:
        pid_file.unlink(missing_ok=True)
    except OSError:
        pass
    return result


def main() -> int:
    res = stop_staff_entry()
    print(json.dumps({"ok": True, **res}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
