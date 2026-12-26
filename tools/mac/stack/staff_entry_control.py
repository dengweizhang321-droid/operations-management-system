"""Optional staff entry & gateway lifecycle helpers.

Default OFF: unless <runtime_dir>/staff-entry-enabled.json exists and has
{"enabled": true}, every hook is a no-op. Any failure here is reported as a
warning and MUST NEVER fail main stack startup, supervisor loops, or publish.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scan_staff_bundle  # noqa: E402
import stack_layout  # noqa: E402
import stack_process  # noqa: E402
import stop_staff_entry  # noqa: E402


def enabled_config(layout: stack_layout.Layout) -> dict | None:
    path = layout.runtime_dir / "staff-entry-enabled.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("enabled") is not True:
        return None
    return data


def _releases_dir(layout: stack_layout.Layout) -> Path:
    return layout.app_root / ".runtime/staff-entry/releases"


def _prune_old_releases(layout: stack_layout.Layout, keep: int = 2) -> None:
    root = _releases_dir(layout)
    if not root.is_dir():
        return
    dirs = sorted(
        (d for d in root.iterdir() if d.is_dir()),
        key=lambda d: d.stat().st_mtime,
        reverse=True,
    )
    for stale in dirs[keep:]:
        shutil.rmtree(stale, ignore_errors=True)


def status_summary(layout: stack_layout.Layout) -> str:
    cfg = enabled_config(layout)
    if not cfg:
        return "Staff entry: disabled"
    entry_port = int(cfg.get("entryPort") or 3100)
    gw_port = int(cfg.get("gatewayPort") or 8443)
    entry_up = stack_process.is_port_listening(entry_port)
    pid_file = layout.runtime_dir / "staff-entry.pids.json"
    gw_alive = False
    if pid_file.is_file():
        try:
            gw_pid = int((json.loads(pid_file.read_text(encoding="utf-8")).get("gateway") or {}).get("pid") or 0)
            gw_alive = gw_pid > 1 and "staff_gateway.mjs" in stack_process.command_line(gw_pid)
        except Exception:
            gw_alive = False
    return f"Staff entry (127.0.0.1:{entry_port}): {'up' if entry_up else 'down'}; gateway (:{gw_port}): {'up' if gw_alive else 'down'}"


def ensure_running(layout: stack_layout.Layout) -> tuple[bool, str]:
    """Best-effort health check / start hook. Never raises to caller."""
    cfg = enabled_config(layout)
    if not cfg:
        return True, "disabled"
    try:
        gw_cfg_path = Path(str(cfg.get("gatewayConfigPath") or ""))
        if not gw_cfg_path.is_file():
            return False, "gateway_config_missing"
        pid_file = layout.runtime_dir / "staff-entry.pids.json"
        records = json.loads(pid_file.read_text(encoding="utf-8")) if pid_file.is_file() else {}
        node_bin = layout.node_bin_dir / "node"
        if not node_bin.is_file():
            node_bin = Path(shutil.which("node") or "")
        if not node_bin.is_file():
            return False, "node_missing"
        gw_pid = int((records.get("gateway") or {}).get("pid") or 0)
        if not (gw_pid > 1 and "staff_gateway.mjs" in stack_process.command_line(gw_pid)):
            log_path = layout.logs_dir / "staff-gateway.log"
            layout.logs_dir.mkdir(parents=True, exist_ok=True)
            with log_path.open("ab") as log_file:
                proc = subprocess.Popen(
                    [str(node_bin), str(layout.app_root / "tools/mac/staff_gateway.mjs"), "--config", str(gw_cfg_path)],
                    cwd=str(layout.app_root),
                    stdout=log_file,
                    stderr=log_file,
                    start_new_session=True,
                )
            records["gateway"] = {"pid": proc.pid, "port": int(cfg.get("gatewayPort") or 8443)}
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.chmod(pid_file, 0o600)
        return True, "ensured"
    except Exception as exc:
        return False, f"staff_entry_ensure_error:{type(exc).__name__}"


def update_after_publish(layout: stack_layout.Layout, commit: str) -> tuple[bool, str]:
    """Build-and-scan hook called after main publish succeeds; never fails main publish."""
    cfg = enabled_config(layout)
    if not cfg:
        return True, "disabled"
    try:
        release_dir = _releases_dir(layout) / commit[:12]
        if release_dir.is_dir():
            secrets_files = [Path(p) for p in cfg.get("secretFiles", []) if isinstance(p, str)]
            findings = scan_staff_bundle.scan_directory(release_dir, scan_staff_bundle.load_secret_values(secrets_files))
            if findings:
                return False, f"bundle_scan_failed:{len(findings)}"
        _prune_old_releases(layout, keep=2)
        return ensure_running(layout)
    except Exception as exc:
        return False, f"staff_entry_update_error:{type(exc).__name__}"


def stop(layout: stack_layout.Layout) -> dict[str, bool]:
    return stop_staff_entry.stop_staff_entry(layout)
