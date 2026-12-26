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
import tarfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scan_staff_bundle  # noqa: E402
import stack_layout  # noqa: E402
import stack_process  # noqa: E402
import stop_staff_entry  # noqa: E402

DEFAULT_ENTRY_PORT = 3100
DEFAULT_GATEWAY_PORT = 8443
DEFAULT_INSPECTOR_PORT = 9231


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


def _staff_root(layout: stack_layout.Layout) -> Path:
    return layout.app_root / ".runtime/staff-entry"


def _releases_dir(layout: stack_layout.Layout) -> Path:
    return _staff_root(layout) / "releases"


def _current_release_file(layout: stack_layout.Layout) -> Path:
    return _staff_root(layout) / "current-release.json"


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


def _private_file_ok(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return not path.is_symlink() and path.is_file() and (info.st_mode & 0o077) == 0


def _active_release_dir(layout: stack_layout.Layout) -> Path | None:
    pointer = _current_release_file(layout)
    if pointer.is_file():
        try:
            data = json.loads(pointer.read_text(encoding="utf-8"))
            rel = Path(str(data.get("path") or ""))
            if rel.is_dir():
                return rel
        except (OSError, ValueError):
            pass
    root = _releases_dir(layout)
    if not root.is_dir():
        return None
    dirs = sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime, reverse=True)
    return dirs[0] if dirs else None


def _export_clean_release(source_repo: Path, commit: str, target_dir: Path) -> None:
    if target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(
        ["git", "-C", str(source_repo), "archive", "--format=tar", commit],
        capture_output=True,
        check=True,
    )
    import io
    with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tf:
        for member in tf.getmembers():
            # Never extract absolute paths, traversal entries, or private env files.
            parts = Path(member.name).parts
            if member.name.startswith("/") or ".." in parts:
                continue
            if member.name.endswith(".dev.vars") or Path(member.name).name.startswith(".env"):
                continue
            tf.extract(member, target_dir)


def status_summary(layout: stack_layout.Layout) -> str:
    cfg = enabled_config(layout)
    if not cfg:
        return "Staff entry: disabled"
    entry_port = int(cfg.get("entryPort") or DEFAULT_ENTRY_PORT)
    gw_port = int(cfg.get("gatewayPort") or DEFAULT_GATEWAY_PORT)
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


def ensure_running(
    layout: stack_layout.Layout,
    *,
    popen=subprocess.Popen,
    command_line_fn=stack_process.command_line,
) -> tuple[bool, str]:
    """Ensure both compiled staff Worker (127.0.0.1:3100) and HTTPS gateway (8443) run."""
    cfg = enabled_config(layout)
    if not cfg:
        return True, "disabled"
    try:
        gw_cfg_path = Path(str(cfg.get("gatewayConfigPath") or ""))
        if not gw_cfg_path.is_file():
            return False, "gateway_config_missing"
        entry_env_path = Path(str(cfg.get("entryEnvPath") or layout.runtime_dir / "config/staff-entry.env"))
        if not _private_file_ok(entry_env_path):
            return False, "entry_env_missing_or_insecure"
        node_bin = layout.node_bin_dir / "node"
        if not node_bin.is_file():
            found = shutil.which("node")
            node_bin = Path(found) if found else Path("")
        if not node_bin.is_file():
            return False, "node_missing"

        pid_file = layout.runtime_dir / "staff-entry.pids.json"
        records = json.loads(pid_file.read_text(encoding="utf-8")) if pid_file.is_file() else {}
        layout.logs_dir.mkdir(parents=True, exist_ok=True)
        entry_port = int(cfg.get("entryPort") or DEFAULT_ENTRY_PORT)
        inspector_port = int(cfg.get("inspectorPort") or DEFAULT_INSPECTOR_PORT)
        gw_port = int(cfg.get("gatewayPort") or DEFAULT_GATEWAY_PORT)
        changed = False

        # 1. Compiled staff Worker on 127.0.0.1:<entry_port> with isolated state and inspector port.
        release_dir = _active_release_dir(layout)
        entry_pid = int((records.get("entry") or {}).get("pid") or 0)
        entry_alive = entry_pid > 1 and "staff-entry" in command_line_fn(entry_pid)
        if not entry_alive:
            if release_dir is None:
                return False, "staff_release_missing"
            wrangler_bin = Path(str(cfg.get("wranglerBin") or layout.app_root / "node_modules/.bin/wrangler"))
            state_dir = _staff_root(layout) / "wrangler-state"
            state_dir.mkdir(parents=True, exist_ok=True)
            entry_log = layout.logs_dir / "staff-entry.log"
            with entry_log.open("ab") as log_file:
                proc = popen(
                    [
                        str(wrangler_bin), "dev", "--local",
                        "--ip", "127.0.0.1",
                        "--port", str(entry_port),
                        "--inspector-port", str(inspector_port),
                        "--persist-to", str(state_dir),
                        "--env-file", str(entry_env_path),
                    ],
                    cwd=str(release_dir),
                    stdout=log_file,
                    stderr=log_file,
                    start_new_session=True,
                )
            records["entry"] = {
                "pid": proc.pid,
                "port": entry_port,
                "inspectorPort": inspector_port,
                "release": str(release_dir),
            }
            changed = True

        # 2. Isolated HTTPS gateway on LAN IP:<gw_port>.
        gw_pid = int((records.get("gateway") or {}).get("pid") or 0)
        if not (gw_pid > 1 and "staff_gateway.mjs" in command_line_fn(gw_pid)):
            gw_log = layout.logs_dir / "staff-gateway.log"
            with gw_log.open("ab") as log_file:
                proc = popen(
                    [str(node_bin), str(layout.app_root / "tools/mac/staff_gateway.mjs"), "--config", str(gw_cfg_path)],
                    cwd=str(layout.app_root),
                    stdout=log_file,
                    stderr=log_file,
                    start_new_session=True,
                )
            records["gateway"] = {"pid": proc.pid, "port": gw_port}
            changed = True

        if changed:
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.chmod(pid_file, 0o600)
        return True, "ensured"
    except Exception as exc:
        return False, f"staff_entry_ensure_error:{type(exc).__name__}"


def update_after_publish(
    layout: stack_layout.Layout,
    commit: str,
    *,
    export_fn=_export_clean_release,
    ensure_fn=ensure_running,
    command_line_fn=stack_process.command_line,
    killpg_fn=os.killpg,
    kill_fn=os.kill,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
    stop_timeout_seconds: float = 10.0,
) -> tuple[bool, str]:
    """Export clean release, run optional build, scan for secrets, keep last 2, never fail main publish."""
    cfg = enabled_config(layout)
    if not cfg:
        return True, "disabled"
    short = commit[:12]
    release_dir = _releases_dir(layout) / short
    try:
        export_fn(layout.source_repo, commit, release_dir)
        build_cmd = cfg.get("buildCommand")
        if isinstance(build_cmd, list) and build_cmd and all(isinstance(part, str) for part in build_cmd):
            subprocess.run(build_cmd, cwd=str(release_dir), check=True, timeout=600)
        secrets_files = [Path(p) for p in cfg.get("secretFiles", []) if isinstance(p, str)]
        findings = scan_staff_bundle.scan_directory(release_dir, scan_staff_bundle.load_secret_values(secrets_files))
        if findings:
            shutil.rmtree(release_dir, ignore_errors=True)
            return False, f"bundle_scan_failed:{len(findings)}"
        pointer = _current_release_file(layout)
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(json.dumps({"commit": commit, "path": str(release_dir)}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _prune_old_releases(layout, keep=2)
        # If the running 3100 entry worker points at a previous release, verify ownership and wait for clean exit before restarting.
        pid_file = layout.runtime_dir / "staff-entry.pids.json"
        if pid_file.is_file():
            try:
                records = json.loads(pid_file.read_text(encoding="utf-8"))
                entry = records.get("entry") if isinstance(records, dict) else None
                entry_pid = int((entry or {}).get("pid") or 0)
                running_release = str((entry or {}).get("release") or "")
                if entry_pid > 1 and running_release and running_release != str(release_dir):
                    import signal
                    cmd = command_line_fn(entry_pid)
                    if cmd and "staff-entry" not in cmd:
                        return False, f"staff_entry_pid_mismatch:{entry_pid}"
                    if cmd and "staff-entry" in cmd:
                        try:
                            killpg_fn(entry_pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                        except OSError:
                            try:
                                kill_fn(entry_pid, signal.SIGTERM)
                            except OSError:
                                pass
                        deadline = monotonic_fn() + max(0.0, stop_timeout_seconds)
                        while command_line_fn(entry_pid) and monotonic_fn() < deadline:
                            sleep_fn(0.1)
                        still_cmd = command_line_fn(entry_pid)
                        if still_cmd and "staff-entry" in still_cmd:
                            try:
                                killpg_fn(entry_pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            except OSError:
                                try:
                                    kill_fn(entry_pid, signal.SIGKILL)
                                except OSError:
                                    pass
                            kill_deadline = monotonic_fn() + 2.0
                            while command_line_fn(entry_pid) and monotonic_fn() < kill_deadline:
                                sleep_fn(0.1)
                            if command_line_fn(entry_pid):
                                return False, f"staff_entry_stop_timeout:{entry_pid}"
                        elif still_cmd:
                            return False, f"staff_entry_pid_mismatch:{entry_pid}"
                    records["entry"] = {}
                    pid_file.write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    os.chmod(pid_file, 0o600)
            except (OSError, ValueError, TypeError):
                pass
        return ensure_fn(layout)
    except Exception as exc:
        shutil.rmtree(release_dir, ignore_errors=True)
        return False, f"staff_entry_update_error:{type(exc).__name__}"


def stop(layout: stack_layout.Layout) -> dict[str, bool]:
    return stop_staff_entry.stop_staff_entry(layout)
