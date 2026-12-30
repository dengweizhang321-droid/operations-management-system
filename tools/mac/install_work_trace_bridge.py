#!/usr/bin/env python3
"""Install and manage the resident-parent FDA launcher for 127.0.0.1:5794 work-trace bridge.

macOS TCC / Full Disk Access (FDA) design:
- The compiled native binary TeruisiWorkTraceBridge.app/Contents/MacOS/TeruisiWorkTraceBridge
  launches the running copy's Python interpreter via posix_spawn() with signal-mask race
  protection and STAYS RESIDENT calling waitpid() while forwarding SIGTERM/SIGINT/SIGHUP.
- NEVER calls execv() in-place, because replacing the executable image with external
  python3.12 overwrites the process code signature and breaks TCC responsible-process FDA.
- Stores its SHA-256 fingerprint OUTSIDE the .app bundle at
  <runtime_dir>/work-trace-launcher.fingerprint.sha256 so the sealed codesign bundle is
  never dirtied. When fingerprint, Info.plist, and `codesign --verify --strict --deep`
  all match, compilation and ad-hoc codesign are SKIPPED so cdhash stays stable.
- Ensures the 0600 secret file exists via stack_layout.ensure_work_trace_bridge_secret()
  before bootstrapping LaunchAgent; the plist NEVER contains plaintext secrets.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import secrets
import subprocess
import sys
import tempfile
from typing import Any

STACK_DIR = Path(__file__).resolve().parent / "stack"
if str(STACK_DIR) not in sys.path:
    sys.path.insert(0, str(STACK_DIR))
import stack_layout  # noqa: E402

os.umask(0o077)

BUNDLE_ID = "com.teruisi.work-trace-bridge"
APP_NAME = "TeruisiWorkTraceBridge"
PLIST_FILENAME = f"{BUNDLE_ID}.plist"
FINGERPRINT_FILENAME = "work-trace-launcher.fingerprint.sha256"
DEFAULT_PORT = 5794


def _c_string_literal(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def render_launcher_c_source(python_bin: Path, bridge_script: Path) -> str:
    py_lit = _c_string_literal(str(python_bin))
    script_lit = _c_string_literal(str(bridge_script))
    return f"""/* Auto-generated resident-parent FDA launcher for {BUNDLE_ID}.
 * Spawns Python child via posix_spawn() with signal-mask race protection and stays
 * resident in waitpid() so macOS TCC attributes child reads to this signed bundle.
 * Never replaces the parent process image in-place.
 */
#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;
static volatile sig_atomic_t g_child_pid = 0;

static void forward_signal(int sig) {{
    int saved_errno = errno;
    pid_t pid = (pid_t)g_child_pid;
    if (pid > 0) {{
        kill(pid, sig);
    }}
    errno = saved_errno;
}}

int main(void) {{
    const char *python_bin = {py_lit};
    const char *bridge_script = {script_lit};
    char *child_argv[4];
    child_argv[0] = (char *)python_bin;
    child_argv[1] = (char *)"-B";
    child_argv[2] = (char *)bridge_script;
    child_argv[3] = NULL;

    sigset_t block_set, old_set;
    sigemptyset(&block_set);
    sigaddset(&block_set, SIGTERM);
    sigaddset(&block_set, SIGINT);
    sigaddset(&block_set, SIGHUP);
    if (sigprocmask(SIG_BLOCK, &block_set, &old_set) != 0) {{
        fprintf(stderr, "{APP_NAME}: sigprocmask(SIG_BLOCK) failed (%d)\\n", errno);
        return 1;
    }}

    struct sigaction sa;
    sa.sa_handler = forward_signal;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = 0;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);

    posix_spawnattr_t attr;
    int attr_rc = posix_spawnattr_init(&attr);
    if (attr_rc != 0) {{
        sigprocmask(SIG_SETMASK, &old_set, NULL);
        fprintf(stderr, "{APP_NAME}: posix_spawnattr_init failed (%d)\\n", attr_rc);
        return 1;
    }}
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSIGMASK);
    posix_spawnattr_setsigmask(&attr, &old_set);

    pid_t child = 0;
    int rc = posix_spawn(&child, python_bin, NULL, &attr, child_argv, environ);
    posix_spawnattr_destroy(&attr);
    if (rc != 0) {{
        sigprocmask(SIG_SETMASK, &old_set, NULL);
        fprintf(stderr, "{APP_NAME}: posix_spawn failed (%d)\\n", rc);
        return 127;
    }}
    g_child_pid = (sig_atomic_t)child;
    sigprocmask(SIG_SETMASK, &old_set, NULL);

    int status = 0;
    for (;;) {{
        pid_t waited = waitpid(child, &status, 0);
        if (waited == -1) {{
            if (errno == EINTR) {{
                continue;
            }}
            fprintf(stderr, "{APP_NAME}: waitpid failed (%d)\\n", errno);
            return 1;
        }}
        break;
    }}

    if (WIFEXITED(status)) {{
        return WEXITSTATUS(status);
    }}
    if (WIFSIGNALED(status)) {{
        return 128 + WTERMSIG(status);
    }}
    return 1;
}}
"""


def build_info_plist_bytes() -> bytes:
    payload = {
        "CFBundleDevelopmentRegion": "zh_CN",
        "CFBundleExecutable": APP_NAME,
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": APP_NAME,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1.0",
        "LSBackgroundOnly": True,
        "LSUIElement": True,
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def compute_launcher_fingerprint(
    c_source: str,
    info_plist_bytes: bytes,
    python_bin: Path,
    bridge_script: Path,
) -> str:
    h = hashlib.sha256()
    h.update(c_source.encode("utf-8"))
    h.update(b"\x00")
    h.update(info_plist_bytes)
    h.update(b"\x00")
    h.update(str(python_bin).encode("utf-8"))
    h.update(b"\x00")
    h.update(str(bridge_script).encode("utf-8"))
    return h.hexdigest()


def _verify_codesign(app_bundle: Path) -> bool:
    if not app_bundle.is_dir():
        return False
    res = subprocess.run(
        ["/usr/bin/codesign", "--verify", "--strict", "--deep", str(app_bundle)],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0


def build_launch_agent_plist_bytes(
    *,
    executable_path: Path,
    secret_file: Path,
    source_repo: Path,
    runtime_dir: Path,
    working_dir: Path,
    logs_dir: Path,
    home: Path,
    node_bin_dir: Path,
    port: int = DEFAULT_PORT,
) -> bytes:
    env_vars = {
        "PATH": f"{home / '.local/bin'}:{node_bin_dir}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "LANG": "en_US.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(secret_file),
        "TERUISI_WORK_TRACE_BRIDGE_PORT": str(port),
        "TERUISI_SOURCE_REPO": str(source_repo),
        "TERUISI_MAC_RUNTIME": str(runtime_dir),
    }
    payload: dict[str, Any] = {
        "Label": BUNDLE_ID,
        "AssociatedBundleIdentifiers": [BUNDLE_ID],
        "ProgramArguments": [str(executable_path)],
        "WorkingDirectory": str(working_dir),
        "KeepAlive": True,
        "RunAtLoad": True,
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Background",
        "EnvironmentVariables": env_vars,
        "StandardOutPath": str(logs_dir / "work-trace-bridge.stdout.log"),
        "StandardErrorPath": str(logs_dir / "work-trace-bridge.stderr.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def install_or_verify_launcher(
    *,
    app_dir: Path,
    plist_dir: Path,
    python_bin: Path,
    bridge_script: Path,
    secret_file: Path,
    source_repo: Path,
    runtime_dir: Path,
    logs_dir: Path,
    home: Path,
    node_bin_dir: Path,
    app_root: Path | None = None,
    port: int = DEFAULT_PORT,
    do_install: bool = False,
    do_kickstart: bool = False,
    no_launchctl: bool = False,
) -> dict[str, Any]:
    app_bundle = app_dir / f"{APP_NAME}.app"
    contents_dir = app_bundle / "Contents"
    macos_dir = contents_dir / "MacOS"
    executable_path = macos_dir / APP_NAME
    info_plist_path = contents_dir / "Info.plist"
    # Stored strictly OUTSIDE .app bundle so codesign's sealed bundle is never modified.
    fingerprint_path = runtime_dir / FINGERPRINT_FILENAME
    plist_path = plist_dir / PLIST_FILENAME
    working_dir = app_root if app_root is not None else runtime_dir.parent.parent

    c_source = render_launcher_c_source(python_bin, bridge_script)
    info_bytes = build_info_plist_bytes()
    expected_fp = compute_launcher_fingerprint(c_source, info_bytes, python_bin, bridge_script)

    existing_fp = ""
    if fingerprint_path.is_file():
        try:
            existing_fp = fingerprint_path.read_text(encoding="utf-8").strip()
        except OSError:
            existing_fp = ""

    binary_exists = executable_path.is_file() and os.access(executable_path, os.X_OK)
    info_matches = info_plist_path.is_file() and info_plist_path.read_bytes() == info_bytes
    signature_ok = _verify_codesign(app_bundle) if binary_exists else False
    fingerprint_matches = bool(binary_exists and info_matches and signature_ok and existing_fp == expected_fp)

    result: dict[str, Any] = {
        "ok": True,
        "bundleId": BUNDLE_ID,
        "appBundle": str(app_bundle),
        "executable": str(executable_path),
        "fingerprintPath": str(fingerprint_path),
        "plistPath": str(plist_path),
        "binaryExists": binary_exists,
        "signatureValid": signature_ok,
        "plistExists": plist_path.is_file(),
        "fingerprint": expected_fp,
        "fingerprintMatches": fingerprint_matches,
        "compiled": False,
        "codesigned": False,
        "plistWritten": False,
        "launchctlAction": "none",
    }

    if not do_install and not do_kickstart:
        return result

    if do_install:
        # Ensure 0600 HMAC secret exists before bootstrapping the LaunchAgent.
        stack_layout.ensure_work_trace_bridge_secret(secret_file.parent, filename=secret_file.name)
        runtime_dir.mkdir(parents=True, exist_ok=True)
        logs_dir.mkdir(parents=True, exist_ok=True)

        if not fingerprint_matches:
            macos_dir.mkdir(parents=True, exist_ok=True)
            for d in (app_bundle, contents_dir, macos_dir):
                os.chmod(d, 0o755)
            # Remove any legacy in-bundle fingerprint file so codesign stays strictly sealed.
            (contents_dir / ".launcher-fingerprint.sha256").unlink(missing_ok=True)

            info_plist_path.write_bytes(info_bytes)
            os.chmod(info_plist_path, 0o644)

            tmp_bin = macos_dir / f".{APP_NAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".c", prefix="teruisi-wt-launcher-", encoding="utf-8", delete=False,
            ) as tmp_c:
                tmp_c.write(c_source)
                tmp_c_path = Path(tmp_c.name)
            try:
                compile_res = subprocess.run(
                    ["/usr/bin/clang", "-O2", "-Wall", "-Wextra", "-o", str(tmp_bin), str(tmp_c_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if compile_res.returncode != 0:
                    raise RuntimeError(f"clang compile failed: {(compile_res.stderr or compile_res.stdout)[:400]}")
                os.chmod(tmp_bin, 0o755)
                os.replace(str(tmp_bin), str(executable_path))
                os.chmod(executable_path, 0o755)
                result["compiled"] = True
            except Exception:
                tmp_bin.unlink(missing_ok=True)
                raise
            finally:
                tmp_c_path.unlink(missing_ok=True)

            sign_res = subprocess.run(
                ["/usr/bin/codesign", "--force", "--sign", "-", "--identifier", BUNDLE_ID, str(app_bundle)],
                capture_output=True,
                text=True,
                check=False,
            )
            if sign_res.returncode != 0:
                raise RuntimeError(f"codesign failed: {(sign_res.stderr or sign_res.stdout)[:400]}")
            if not _verify_codesign(app_bundle):
                raise RuntimeError("codesign verification failed after signing")
            result["codesigned"] = True
            result["signatureValid"] = True

            tmp_fp = fingerprint_path.with_name(f".{FINGERPRINT_FILENAME}.{os.getpid()}.tmp")
            tmp_fp.write_text(expected_fp + "\n", encoding="utf-8")
            os.chmod(tmp_fp, 0o600)
            os.replace(str(tmp_fp), str(fingerprint_path))
            result["binaryExists"] = True
            result["fingerprintMatches"] = True

        plist_bytes = build_launch_agent_plist_bytes(
            executable_path=executable_path,
            secret_file=secret_file,
            source_repo=source_repo,
            runtime_dir=runtime_dir,
            working_dir=working_dir,
            logs_dir=logs_dir,
            home=home,
            node_bin_dir=node_bin_dir,
            port=port,
        )
        plist_dir.mkdir(parents=True, exist_ok=True)
        existing_plist = plist_path.read_bytes() if plist_path.is_file() else b""
        if existing_plist != plist_bytes:
            tmp_plist = plist_path.with_name(f".{PLIST_FILENAME}.{os.getpid()}.tmp")
            tmp_plist.write_bytes(plist_bytes)
            os.chmod(tmp_plist, 0o644)
            os.replace(str(tmp_plist), str(plist_path))
            result["plistWritten"] = True
        result["plistExists"] = True

    if not no_launchctl and (do_install or do_kickstart):
        if not plist_path.is_file():
            raise RuntimeError(f"LaunchAgent plist missing: {plist_path}")
        domain = f"gui/{os.getuid()}"
        target = f"{domain}/{BUNDLE_ID}"
        probe = subprocess.run(
            ["/bin/launchctl", "print", target],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode != 0:
            boot = subprocess.run(
                ["/bin/launchctl", "bootstrap", domain, str(plist_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if boot.returncode != 0:
                raise RuntimeError(f"launchctl bootstrap failed: {(boot.stderr or boot.stdout)[:300]}")
            result["launchctlAction"] = "bootstrapped"
        elif result["plistWritten"]:
            # kickstart alone does not reload modified on-disk plist keys/env vars.
            subprocess.run(
                ["/bin/launchctl", "bootout", target],
                capture_output=True,
                text=True,
                check=False,
            )
            boot = None
            for attempt in range(3):
                boot = subprocess.run(
                    ["/bin/launchctl", "bootstrap", domain, str(plist_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if boot.returncode == 0:
                    break
                if attempt < 2:
                    import time as _time
                    _time.sleep(0.4)
            if boot is None or boot.returncode != 0:
                err_txt = (boot.stderr or boot.stdout)[:300] if boot is not None else "unknown"
                raise RuntimeError(f"launchctl reload bootstrap failed: {err_txt}")
            result["launchctlAction"] = "reloaded"
        elif do_kickstart or result["compiled"]:
            ks = subprocess.run(
                ["/bin/launchctl", "kickstart", "-k", target],
                capture_output=True,
                text=True,
                check=False,
            )
            if ks.returncode != 0:
                raise RuntimeError(f"launchctl kickstart failed: {(ks.stderr or ks.stdout)[:300]}")
            result["launchctlAction"] = "kickstarted"
        else:
            result["launchctlAction"] = "already_loaded"

    return result


def main(argv: list[str] | None = None) -> int:
    layout = stack_layout.load()
    parser = argparse.ArgumentParser(description="安装、核验或重启 5794 本机工作痕迹只读桥（常驻父进程 FDA 启动器）")
    parser.add_argument("--check", action="store_true", help="仅检查 .app、指纹、签名与 LaunchAgent 状态")
    parser.add_argument("--install", action="store_true", help="幂等安装/更新启动器与 LaunchAgent（指纹不变不重编不重签）")
    parser.add_argument("--kickstart", action="store_true", help="通过 launchctl kickstart -k 重启服务")
    parser.add_argument("--no-launchctl", action="store_true", help="跳过 launchctl 操作（适合离线单测或预生成）")
    parser.add_argument("--app-dir", type=Path, default=layout.home / "Applications")
    parser.add_argument("--plist-dir", type=Path, default=layout.home / "Library/LaunchAgents")
    parser.add_argument("--python-bin", type=Path, default=layout.venv_python)
    parser.add_argument("--bridge-script", type=Path, default=layout.app_root / "tools/mac/work_trace_local_bridge.py")
    parser.add_argument("--secret-file", type=Path, default=layout.pg_root / "work_trace_bridge.secret")
    parser.add_argument("--source-repo", type=Path, default=layout.source_repo)
    parser.add_argument("--app-root", type=Path, default=layout.app_root)
    parser.add_argument("--runtime-dir", type=Path, default=layout.runtime_dir)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)

    do_install = bool(args.install)
    do_kickstart = bool(args.kickstart)
    if not do_install and not do_kickstart and not args.check:
        args.check = True

    if do_install and not args.no_launchctl and args.python_bin == layout.venv_python and args.bridge_script == layout.app_root / "tools/mac/work_trace_local_bridge.py":
        layout.require_running_copy()

    try:
        res = install_or_verify_launcher(
            app_dir=args.app_dir,
            plist_dir=args.plist_dir,
            python_bin=args.python_bin,
            bridge_script=args.bridge_script,
            secret_file=args.secret_file,
            source_repo=args.source_repo,
            runtime_dir=args.runtime_dir,
            logs_dir=args.runtime_dir / "logs",
            home=layout.home,
            node_bin_dir=layout.node_bin_dir,
            app_root=args.app_root,
            port=args.port,
            do_install=do_install,
            do_kickstart=do_kickstart,
            no_launchctl=args.no_launchctl,
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
