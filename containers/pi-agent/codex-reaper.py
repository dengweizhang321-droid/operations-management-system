"""Per-turn PID 1 (second review item 3): codex-host.mjs spawns this instead
of the real `codex` binary directly. It becomes a child-subreaper via
prctl(PR_SET_CHILD_SUBREAPER) before exec'ing the real codex as its own
child, so every orphan a model-started background job leaves behind
(`setsid sleep 300 &`, or anything exec_command runs under a PTY that
detaches from codex's own process group) gets reparented to *this* process
instead of to the container's real PID 1 (codex-host.mjs/entrypoint.mjs) --
and, unlike that real PID 1, this one actually calls waitpid() on everything
that lands under it, reaping zombies for real instead of only being able to
SIGKILL and then never reap them (see codex-host.mjs's own sweepStrayProcesses/
countZombieProcesses comments for why pure Node cannot do this itself).

Sequencing note (second review, fixed after the first draft): codex-host.mjs's
own /proc sweep (sweepStrayProcesses) runs from the spawned child's 'close'
event, which does not fire until *this* process exits -- so if this process
killed nothing and exited immediately once codex itself exited, any detached
orphan would just get reparented one level further up, to codex-host.mjs's
own PID 1, the instant this process exits, recreating the exact un-reapable-
zombie problem this file exists to avoid. Rather than try to race this
process's exit against codex-host.mjs's /proc-based sweep, this file does its
own kill+reap sweep of its remaining descendants on abort, entirely within
the single process that is actually in a position to both kill and reap them
atomically; codex-host.mjs's own sweepStrayProcesses stays as an unrelated,
redundant defense-in-depth layer, not something this file's correctness
depends on.

Usage: codex-reaper.py <codex-binary> [codex-args...]
Stdin/stdout/stderr are inherited as-is (codex-host.mjs sets up the pipes on
*this* process when it spawns it; this process never creates its own pipes
for the real codex, which inherits the same fds directly via os.execvp, not
via a second layer of piping). Exit code mirrors the real codex's exit
status/signal, matching what codex-host.mjs's child.on('close') already
expects from the process it spawned directly.

Contract: docs/ai-capability-gap-plan-20261204/CODEX-PILOT-CONTRACT.md
section 2.6 (known-limitation item 3, second review).
"""
import ctypes
import os
import re
import signal
import sys
import time

PR_SET_CHILD_SUBREAPER = 36
REAP_POLL_INTERVAL_S = 0.02
# Upper bound (contract's own "设一个上限时间" allowance): how long this
# process waits, after sending SIGKILL to every remaining descendant on
# abort, for waitpid() to actually report them exited, before giving up on
# any stragglers individually and exiting anyway. SIGKILL is not
# interruptible/ignorable, so this only ever covers the kernel's own
# scheduling latency in delivering it and running the exit path, not any
# real amount of process shutdown work.
KILL_DRAIN_TIMEOUT_S = 5.0


def become_subreaper():
    libc = ctypes.CDLL('libc.so.6', use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, 'prctl(PR_SET_CHILD_SUBREAPER) failed')


def reap_available():
    """One non-blocking pass: reaps every child/orphan currently reportable
    via waitpid(-1, WNOHANG) without blocking on any of them. Returns True
    if anything was actually reaped this pass."""
    reaped_any = False
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break  # no children left at all
        if pid == 0:
            break  # children exist but none have exited yet
        reaped_any = True
    return reaped_any


def live_descendant_pids(own_pid):
    """Every PID under /proc that is still alive, excluding this process's
    own pid. This container runs exactly one uid under PID 1 for the whole
    container lifetime plus this reaper and whatever it has spawned, so --
    same reasoning codex-host.mjs's own sweepStrayProcesses already relies
    on -- anything else visible here is necessarily part of this turn's
    process tree, detached or not."""
    pids = []
    try:
        entries = os.listdir('/proc')
    except OSError:
        return pids
    for name in entries:
        if not re.fullmatch(r'\d+', name):
            continue
        pid = int(name)
        if pid == own_pid:
            continue
        pids.append(pid)
    return pids


def kill_and_reap_descendants(own_pid):
    """Abort-path cleanup: SIGKILL every remaining descendant and wait
    (bounded) until waitpid() has actually reaped each one this process can
    see exit. Returns the list of pids targeted (evidence only)."""
    targeted = []
    for pid in live_descendant_pids(own_pid):
        try:
            os.kill(pid, signal.SIGKILL)
            targeted.append(pid)
        except ProcessLookupError:
            pass  # already gone
    if not targeted:
        return targeted
    deadline = time.monotonic() + KILL_DRAIN_TIMEOUT_S
    while time.monotonic() < deadline:
        reap_available()
        if not any(os.path.exists(f'/proc/{pid}') for pid in targeted):
            break
        time.sleep(REAP_POLL_INTERVAL_S)
    return targeted


def main():
    if len(sys.argv) < 2:
        print('codex_reaper_missing_binary', file=sys.stderr)
        return 70
    own_pid = os.getpid()
    become_subreaper()
    codex_pid = os.fork()
    if codex_pid == 0:
        # Child: exec the real codex, inheriting stdin/stdout/stderr
        # directly (no pipe layer added here) and the exact argv/env this
        # process itself was given.
        try:
            os.execvp(sys.argv[1], sys.argv[1:])
        except OSError as error:
            print(f'codex_reaper_exec_failed:{error.errno}', file=sys.stderr)
            os._exit(70)
        os._exit(70)  # unreachable; execvp either replaces the process or raises

    codex_status = None
    aborted = False

    def forward_signal(signum, _frame):
        nonlocal aborted
        aborted = True
        try:
            os.kill(codex_pid, signum)
        except ProcessLookupError:
            pass
    signal.signal(signal.SIGINT, forward_signal)
    signal.signal(signal.SIGTERM, forward_signal)

    # Reap in a loop. Every waitpid(-1, 0) call reaps *any* child of this
    # process -- the real codex, plus any orphan a model-started background
    # job left behind that got reparented here precisely because this
    # process (not codex-host.mjs) is now the nearest subreaper ancestor.
    # Loop until codex's own pid has been seen exiting; codex_status is
    # only set once, the first time waitpid() reports that specific pid.
    while codex_status is None:
        try:
            pid, status = os.waitpid(-1, 0)
        except InterruptedError:
            continue
        except ChildProcessError:
            # No children at all -- should not happen before codex itself
            # has been reaped, since codex_pid is always our direct child,
            # but fail safe rather than loop forever on an impossible state.
            break
        if pid == codex_pid:
            codex_status = status

    if aborted:
        # codex exited because of a forwarded abort signal -- any process-
        # group-detached orphan is this process's problem alone to clean
        # up now, before it exits and loses the ability to reap anything
        # (see module docstring's sequencing note). A normal (non-aborted)
        # completion never reaches this branch at all: contract 7.2
        # explicitly allows a background job started in a successfully
        # completed turn to outlive that turn.
        kill_and_reap_descendants(own_pid)
    else:
        # Opportunistic, non-blocking: reap whatever already-exited
        # children are immediately reportable, without waiting on or
        # killing anything still legitimately running in the background.
        reap_available()

    if codex_status is None:
        return 70
    if os.WIFEXITED(codex_status):
        return os.WEXITSTATUS(codex_status)
    if os.WIFSIGNALED(codex_status):
        # Mirror a signal-terminated child the same way a shell does:
        # 128 + signal number. codex-host.mjs's own child.on('close', (code,
        # signal) => ...) reads Node's own signal-name convention instead,
        # but this reaper process is not a Node child_process -- the
        # calling codex-host.mjs code (second review) reads this numeric
        # exit status and treats any nonzero value the same way
        # (codex_exit_<code> in the runner, contract 3.6).
        return 128 + os.WTERMSIG(codex_status)
    return 70


if __name__ == '__main__':
    sys.exit(main())
