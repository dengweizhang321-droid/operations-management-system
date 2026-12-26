"""Who listens on 3000, and who may run `mac_verify_stack.py start` right now.

Shared by the publisher and the stack script. Both used to trust the pid in
services.pids.json: after two concurrent starts it named the Vite process that lost
the port, so a publish stopped nothing. Here the listener itself is the truth, and a
process counts as ours only if it runs this running copy's Vite with the exact
arguments below. Anything else is never signalled.
"""
from __future__ import annotations

from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import signal
import socket
import subprocess
import time
from typing import IO, Callable
import unicodedata

STOP_TIMEOUT_SECONDS = 20.0


def is_port_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def listener_pids(port: int) -> list[int]:
    res = subprocess.run(["/usr/sbin/lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
                         capture_output=True, text=True, check=False)
    return [int(pid) for pid in res.stdout.split()]


def confirmed_listeners(port: int) -> list[int]:
    """Listening pids, or raise: a query that failed must not read as "the port is free"."""
    try:
        res = subprocess.run(["/usr/sbin/lsof", "-nP", "-w", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
                             capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"无法查询端口 {port} 的监听进程（{type(exc).__name__}）") from exc
    # lsof exits 1 and says nothing when nobody listens.
    if res.returncode == 0 or (res.returncode == 1 and not res.stdout.strip() and not res.stderr.strip()):
        return [int(pid) for pid in res.stdout.split()]
    raise RuntimeError(f"无法查询端口 {port} 的监听进程（lsof 退出码 {res.returncode}）")


def port_released(port: int) -> bool:
    """True only when lsof says nobody listens and nothing answers; a failed query is not a release."""
    try:
        return not confirmed_listeners(port) and not is_port_listening(port)
    except RuntimeError:
        return False


def command_line(pid: int) -> str:
    # Without a UTF-8 locale ps prints the Chinese part of the path as M-hM-?... and nothing matches.
    res = subprocess.run(["/bin/ps", "-ww", "-p", str(pid), "-o", "command="],
                         capture_output=True, check=False, env={"LC_ALL": "en_US.UTF-8"})
    return res.stdout.decode("utf-8", errors="replace").strip()


def django_owned(record: dict, backend: Path) -> bool:
    """A stale services.pids.json must not signal a different process."""
    pid, port = int(record["pid"]), int(record["port"])
    if pid <= 1 or not 1024 <= port <= 65535:
        raise RuntimeError("Django 进程记录无效")
    owners = set(listener_pids(port))
    command = command_line(pid)
    if not owners and not command and not is_port_listening(port):
        return False
    # Without a UTF-8 locale lsof escapes the Chinese part of the path, as ps does.
    cwd = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                         capture_output=True, timeout=5, check=False, env={"LC_ALL": "en_US.UTF-8"})
    paths = unicodedata.normalize("NFC", cwd.stdout.decode("utf-8", "replace")).splitlines()
    if (owners != {pid} or "n" + unicodedata.normalize("NFC", str(backend.resolve())) not in paths
            or f" -m waitress --listen=127.0.0.1:{port} " not in command
            or f" --ident=teruisi-mac-{record.get('processRole')} " not in command
            or not command.endswith(" teruisi_backend.wsgi:application")):
        raise RuntimeError(f"Django 端口 {port} 进程身份不明，拒绝停止")
    return True


def verified_django(port: int, process_role: str, backend: Path) -> dict | None:
    """The record naming this copy's service on `port`, taken from the listener itself.
    None when nothing listens; raises when the listener cannot be proven ours. Never signals."""
    owners = confirmed_listeners(port)
    if not owners:
        if is_port_listening(port):
            raise RuntimeError(f"Django 端口 {port} 有程序应答但查不到监听进程，身份不明")
        return None
    record = {"pid": owners[0], "port": port, "processRole": process_role}
    return record if django_owned(record, backend) else None  # exited between the two looks


def wait_until(done: Callable[[], bool], timeout: float, interval: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout
    while not done():
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)
    return True


def acquire_lock(path: Path, timeout: float) -> IO[str] | None:
    """Exclusive flock within `timeout` seconds, or None. Closing the file releases it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a")

    def locked() -> bool:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    if wait_until(locked, timeout, interval=0.5):
        return handle
    handle.close()
    return None


@dataclass(frozen=True)
class FrontendWorker:
    """The Vite process of one running copy on one port."""

    vite_bin: Path
    port: int

    def arguments(self) -> list[str]:
        return [str(self.vite_bin), "--host", "127.0.0.1", "--port", str(self.port), "--strictPort"]

    def owns(self, pid: int) -> bool:
        expected = " " + " ".join(self.arguments())
        return unicodedata.normalize("NFC", command_line(pid)).endswith(unicodedata.normalize("NFC", expected))

    def own_listeners(self) -> list[int]:
        return [pid for pid in listener_pids(self.port) if self.owns(pid)]

    def require_no_stranger(self) -> list[int]:
        """Our listeners; raises when somebody we cannot identify holds the port."""
        own = self.own_listeners()
        if not own and is_port_listening(self.port):
            raise RuntimeError(f"前端端口 {self.port} 已被其他进程占用（PID {listener_pids(self.port) or '未知'}），"
                               "不是本运行副本的网页进程，未结束它")
        return own

    def terminate(self, pid: int) -> None:
        try:
            # start_stack gives the worker its own session, so its group is only Vite and workerd.
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    def stop(self, recorded_pid: int = 0, timeout: float = STOP_TIMEOUT_SECONDS) -> list[int]:
        """Stop our worker, whatever pid was recorded, and wait until the port is free."""
        targets = self.require_no_stranger()
        if recorded_pid > 0 and recorded_pid not in targets and self.owns(recorded_pid):
            targets.append(recorded_pid)  # ours but not listening, e.g. still starting
        for pid in targets:
            self.terminate(pid)
        if targets and not wait_until(
                lambda: not is_port_listening(self.port) and not any(self.owns(pid) for pid in targets), timeout):
            raise RuntimeError(f"网页进程 {targets} 在 {timeout:g} 秒内未退出或端口 {self.port} 未释放")
        return targets
