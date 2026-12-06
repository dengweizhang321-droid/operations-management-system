"""Per-turn PID 1 (contract 2.6, known-limitation item 3): codex-host.mjs
spawns this instead of the real `codex` binary directly. It becomes a child
subreaper via prctl(PR_SET_CHILD_SUBREAPER) before exec'ing the real codex
as its own child, so every orphan a model-started background job leaves
behind (`setsid sleep 300 &`, or anything exec_command runs under a PTY
that detaches from codex's own process group) gets reparented to *this*
process instead of to the container's real PID 1 (codex-host.mjs/
entrypoint.mjs) -- and, unlike that real PID 1, this one actually calls
waitpid() on everything that lands under it, reaping zombies for real
instead of only being able to SIGKILL and then never reap them (see
codex-host.mjs's own sweepStrayProcesses/countZombieProcesses comments for
why pure Node cannot do this itself).

Third review (2026-12-06), four corrections to the first draft; fourth
review (2026-12-06, same day) fixes a race the third review's own prelude
design had: codex inherits the same stdout this process primes, and starts
writing its own --json event stream (its first line is always
thread.started) the moment exec() replaces this forked child -- there was
no ordering guarantee the priming line written by *this* (parent) process
landed in the pipe before codex's own first line did, or even that the two
did not interleave mid-line. The priming line now goes out a dedicated
side-channel fd (fd 3) instead of stdout, so stdout carries nothing but
codex's own bytes from the very first one.

1. Process-group isolation. This process puts itself in its own new
   session/process group (os.setsid()) before forking codex, and puts
   codex in a *separate* new process group of its own (the forked child
   calls os.setpgid(0, 0) before exec'ing). codex-host.mjs's killGroup()
   therefore targets codex's own group (the pid Node tracks is this
   reaper's pid; codex-host.mjs reads back the real codex pid once, from
   this process's own fd 3 prelude, to compute the group it actually
   needs to signal -- see the fourth-review note above) and never reaches
   this reaper process itself. A forceful SIGKILL at the abort-grace
   timeout, or on the stderr-limit path, can now never kill this reaper
   out from under its own cleanup.
2. No signal forwarding. The previous draft had this process catch
   SIGINT/SIGTERM and forward them to codex's pid. That was always
   redundant (codex-host.mjs already signals codex's own process group
   directly, which includes codex whether or not this reaper is also a
   signal target) and, combined with #1's group separation, is no longer
   even reachable the same way (codex-host.mjs's signal reaches codex's
   group, not this reaper's). This process installs no SIGINT/SIGTERM
   handlers of its own.
3. Cleanup is unconditional, not abort-only. The first draft only
   kill+reaped remaining descendants when codex exited because of a
   forwarded signal, leaving a background job started during a normally-
   completed turn to become an unreapable zombie later once this process
   exits (contract 7.2 originally allowed such a job to outlive the
   turn; this is revised -- see the contract's own updated text). Chosen
   deliberately over the alternative (a long-lived subreaper spanning the
   whole session) because the pilot does not need cross-turn background
   persistence and a short-lived per-turn reaper is simpler to reason
   about and test.
4. Descendant scoping. The first draft's live_descendant_pids() listed
   *every* PID visible under /proc except its own -- which, in a
   container where a concurrent `docker exec` (file transfer, terminal,
   process_inventory probe) is also running, would kill processes this
   reaper has no business touching at all. This is rebuilt from a real
   /proc/<pid>/stat ppid walk, but rooted at *two* pids, not one -- a
   second real-container measurement during this same review caught a
   bug in an earlier version of this fix that only rooted the walk at
   codex_pid: the instant a setsid-detached orphan's original parent
   (itself still under codex_pid's own subtree) exits, the kernel
   reparents the orphan directly onto *this reaper's own pid* (the
   nearest living subreaper ancestor), not onto anything still under
   codex_pid. A walk rooted only at codex_pid therefore never finds it,
   and it survives untouched -- confirmed on a real container where a
   `setsid sleep 300 &` outlived every single abort round under that
   version. kill_and_reap_descendants() now walks from {codex_pid,
   own_pid} together (own_pid itself excluded from the kill targets),
   which a corrected real-container measurement (see the contract's own
   report) confirmed reaps it correctly while still never touching a
   concurrent `docker exec` session's own, unrelated process tree.

Usage: codex-reaper.py <codex-binary> [codex-args...]
Stdin/stdout/stderr are inherited as-is by codex (codex-host.mjs sets up
the pipes on *this* process when it spawns it; this process never creates
a second layer of piping for codex). Fourth review (2026-12-06): the
priming line (the forked codex pid, newline-terminated) is written to fd 3,
a side channel codex-host.mjs opens as a fourth stdio pipe specifically for
this -- never to stdout, which codex itself starts writing `--json` event
lines to the instant exec() replaces this forked child, with no ordering
guarantee against whatever this (parent) process might still be writing to
that same shared pipe. fd 3 is closed before codex is exec'ed (never
inherited by codex itself; see become_subreaper()'s caller in main() and
the child branch below), so codex never sees it and stdout carries nothing
but codex's own bytes from its very first line. If fd 3 is not open (e.g.
this script run directly, outside codex-host.mjs's four-pipe spawn, as the
unit tests do by never calling main()) the prelude write is skipped
entirely rather than falling back to stdout -- a silent fallback would
reintroduce exactly the race this review fixes for any caller that forgot
to wire fd 3 up. Exit code mirrors the real codex's exit status/signal
(128+signum on a signal-terminated exit, matching shell convention),
matching what codex-host.mjs's child.on('close') already expects from the
process it spawned directly.

Contract: docs/ai-capability-gap-plan-20261204/CODEX-PILOT-CONTRACT.md
section 2.6 (known-limitation item 3), third/fourth review.
"""
import os
import re
import sys
import time

try:
    import ctypes
except ImportError:  # pragma: no cover - ctypes is always available on CPython
    ctypes = None

PR_SET_CHILD_SUBREAPER = 36
REAP_POLL_INTERVAL_S = 0.02
# Upper bound: how long this process waits, after sending SIGKILL to every
# remaining descendant, for waitpid() to actually report them exited,
# before giving up on any stragglers individually and exiting anyway.
# SIGKILL is not interruptible/ignorable, so this only ever covers the
# kernel's own scheduling latency in delivering it and running the exit
# path, not any real amount of process shutdown work.
KILL_DRAIN_TIMEOUT_S = 5.0
# fd 3: the side-channel codex-host.mjs opens as a fourth stdio pipe purely
# to read this process's priming line back, never shared with stdout (see
# the fourth-review module docstring note for why stdout itself is no
# longer safe to use for this).
PRELUDE_FD = 3


def ensure_own_session(getpid=None, getsid=None, setsid=None):
    """Become a session (and process group) leader unless already one.

    codex-host.mjs spawns this script with detached:true, which already
    calls setsid() in the child; a second setsid() then fails with EPERM.
    """
    getpid = getpid or os.getpid
    getsid = getsid or os.getsid
    setsid = setsid or os.setsid
    if getsid(0) != getpid():
        setsid()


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


def read_ppid(pid, open_fn=open):
    """The parent pid of `pid`, from /proc/<pid>/stat (field 4, the same
    file server.py's process_inventory() and this file's own
    countZombieProcesses-equivalent logic already parse this way: split on
    the last ')' to skip over a comm field that can itself contain spaces
    or parentheses). Returns None if the pid is already gone. `open_fn` is
    injectable so the pure selection logic can be unit-tested without a
    real /proc; production never overrides it."""
    try:
        with open_fn(f'/proc/{pid}/stat', 'r') as handle:
            stat = handle.read()
    except OSError:
        return None
    fields = stat[stat.rfind(')') + 1:].strip().split()
    # fields[0] is state; fields[1] is ppid (stat's own field 4, 1-indexed,
    # i.e. two past the comm/state pair this split already consumed).
    try:
        return int(fields[1])
    except (IndexError, ValueError):
        return None


def descendant_tree_pids(root_pids, listdir_fn=os.listdir, open_fn=open):
    """Every PID currently alive whose ppid chain leads back to any pid in
    root_pids (none of root_pids themselves are included in the result),
    built from a real /proc walk -- never "everything in /proc except my
    own pid" (the bug third review flagged: that would also catch an
    unrelated `docker exec` session's processes, which never descend from
    codex's own pid at all and must never be touched here). `root_pids`
    accepts either a single int or an iterable of ints -- a set of roots
    is required, not just codex's own pid, for the reason
    kill_and_reap_descendants's own docstring explains: once a model-
    started background job detaches (`setsid .. &`) and its immediate
    parent (inside codex's own tree) exits, the kernel reparents it
    directly to *this* process (the nearest living subreaper ancestor),
    so its ppid becomes this reaper's own pid, no longer any pid under
    codex_pid's own subtree at all. `listdir_fn`/`open_fn` are injectable
    so this selection logic can be unit-tested on any host OS; production
    never overrides them."""
    roots = {root_pids} if isinstance(root_pids, int) else set(root_pids)
    try:
        entries = listdir_fn('/proc')
    except OSError:
        return []
    ppid_of = {}
    for name in entries:
        if not re.fullmatch(r'\d+', name):
            continue
        pid = int(name)
        ppid = read_ppid(pid, open_fn)
        if ppid is not None:
            ppid_of[pid] = ppid
    descendants = []
    changed = True
    known_ancestors = set(roots)
    # Fixed-point expansion: a pid belongs if its ppid is already known to
    # be one of the roots or a pid already found to belong -- handles
    # arbitrary depth (codex -> exec_command's shell -> a backgrounded
    # setsid chain, or a setsid orphan reparented straight onto this
    # reaper's own pid) regardless of /proc's listing order.
    while changed:
        changed = False
        for pid, ppid in ppid_of.items():
            if pid in known_ancestors or pid in descendants:
                continue
            if ppid in known_ancestors:
                descendants.append(pid)
                known_ancestors.add(pid)
                changed = True
    return [pid for pid in descendants if pid not in roots]


def kill_and_reap_descendants(codex_pid, own_pid, listdir_fn=os.listdir, open_fn=open, kill_fn=None, waitpid_fn=None):
    """SIGKILL every PID still rooted under codex_pid's own tree *and*
    every PID reparented directly onto own_pid (this reaper's own pid --
    required because a setsid-detached orphan's ppid becomes this
    process's pid, not codex_pid's, the instant its original parent under
    codex_pid's tree exits; a walk rooted only at codex_pid misses it
    entirely, which is exactly the bug a real-container measurement
    caught in this review: the orphan survived every single round because
    this function, as first written, only ever looked under codex_pid).
    own_pid itself is never a kill target. Waits (bounded) until waitpid()
    has actually reaped each targeted pid this process can see exit.
    Returns the list of pids targeted (evidence only). `listdir_fn`/
    `open_fn`/`kill_fn` are injectable so the pid-selection half of this
    (which pids get signalled -- the actual bug third review flagged) can
    be unit-tested without a real /proc or the ability to signal real
    processes; `waitpid_fn` likewise lets a test observe the drain loop
    without a real kernel reaping anything. Production never overrides
    any of them."""
    kill_fn = kill_fn or os.kill
    targets = [codex_pid, *descendant_tree_pids({codex_pid, own_pid}, listdir_fn, open_fn)]
    targeted = []
    for pid in targets:
        if pid == own_pid:
            continue
        try:
            kill_fn(pid, 9)  # SIGKILL
            targeted.append(pid)
        except ProcessLookupError:
            pass  # already gone
    if not targeted:
        return targeted
    if waitpid_fn is None:
        deadline = time.monotonic() + KILL_DRAIN_TIMEOUT_S
        while time.monotonic() < deadline:
            reap_available()
            if not any(os.path.exists(f'/proc/{pid}') for pid in targeted):
                break
            time.sleep(REAP_POLL_INTERVAL_S)
    else:
        waitpid_fn(targeted)
    return targeted


def main():
    if len(sys.argv) < 2:
        print('codex_reaper_missing_binary', file=sys.stderr)
        return 70
    if ctypes is None:
        print('codex_reaper_ctypes_unavailable', file=sys.stderr)
        return 70
    # Third review item 1: this process (and everything under it) lives in
    # its own new session/process group, separate from whatever group
    # spawned it (codex-host.mjs's own spawn() call). codex-host.mjs's
    # killGroup() must never be able to reach this process via a group
    # signal -- os.setsid() both detaches from any controlling terminal
    # (irrelevant here, stdio is pipes) and makes this process a brand new
    # process group leader in one call.
    ensure_own_session()
    become_subreaper()
    codex_pid = os.fork()
    if codex_pid == 0:
        # Child: its own new process group (separate from this reaper's),
        # so codex-host.mjs's killGroup(codexPgid, signal) reaches codex
        # and everything it spawns without ever reaching this reaper.
        # Fourth review: fd 3 (the prelude side channel) is closed here,
        # before exec, so codex itself never inherits it -- codex has no
        # business writing to, or even knowing about, the channel this
        # reaper uses to tell codex-host.mjs its pid. Closing (rather than
        # just leaving O_CLOEXEC unset and hoping) is the simplest correct
        # choice: this fd is only ever meaningful to the parent half below,
        # never to codex, and a close() that fails because fd 3 was never
        # open to begin with (see the no-fd-3 fallback note below) is
        # harmless.
        try:
            os.close(PRELUDE_FD)
        except OSError:
            pass
        os.setpgid(0, 0)
        try:
            os.execvp(sys.argv[1], sys.argv[1:])
        except OSError as error:
            print(f'codex_reaper_exec_failed:{error.errno}', file=sys.stderr)
            os._exit(70)
        os._exit(70)  # unreachable; execvp either replaces the process or raises

    # Priming line (fourth review): written to fd 3, never to stdout --
    # codex itself starts writing its own --json event stream to stdout
    # the instant exec() above replaces the forked child, with no
    # ordering guarantee against this write, so sharing stdout for both
    # was the race this review fixes. codex-host.mjs opens fd 3 as a
    # fourth stdio pipe specifically to read this one line back (the real
    # codex pid, hence its process group, which os.setpgid(0, 0) above
    # just made equal to that pid), then this process closes its own end
    # so the host side sees EOF on that pipe once the line has been sent.
    #
    # fd 3 not being open at all (ValueError: a Python file object cannot
    # be constructed from a closed/invalid fd, or OSError: EBADF from the
    # low-level write) means this script was run outside
    # codex-host.mjs's four-pipe spawn contract -- e.g. directly, as the
    # unit tests do by importing this module without ever calling main().
    # Chosen behavior: skip the write silently and continue: the reaper's
    # actual job (subreaper + reap-on-exit) does not depend on the
    # prelude at all, and a caller that genuinely needs the pid (i.e.
    # codex-host.mjs itself) always does supply fd 3, so there is no
    # production path where silently continuing here hides a real
    # problem from codex-host.mjs's own side, which still fails closed
    # (codex_reaper_prelude_invalid) if its own fd 3 read does not get a
    # well-formed line in time.
    try:
        with os.fdopen(PRELUDE_FD, 'w') as prelude:
            prelude.write(f'{codex_pid}\n')
    except OSError:
        pass

    codex_status = None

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

    # Third review item 3 (option a, user's stated preference): cleanup is
    # unconditional on every turn end, not only when codex exited because
    # of a forwarded abort. The pilot does not need a background job to
    # outlive its turn; contract 7.2's text is updated to match. This also
    # means checkZombies() on the codex-host.mjs side should find nothing
    # left behind after *any* turn, not only an aborted one. own_pid
    # (this process's own pid) is passed as a second root -- see
    # kill_and_reap_descendants's own docstring for why a walk rooted
    # only at codex_pid misses a setsid-detached orphan whose parent
    # already exited under codex_pid's tree (a real bug a real-container
    # measurement caught in this review).
    kill_and_reap_descendants(codex_pid, os.getpid())

    if codex_status is None:
        return 70
    if os.WIFEXITED(codex_status):
        return os.WEXITSTATUS(codex_status)
    if os.WIFSIGNALED(codex_status):
        # Mirror a signal-terminated child the same way a shell does:
        # 128 + signal number. codex-host.mjs's own child.on('close', (code,
        # signal) => ...) reads Node's own signal-name convention instead,
        # but this reaper process is not a Node child_process -- the
        # calling codex-host.mjs code reads this numeric exit status and
        # treats any nonzero value the same way (codex_exit_<code> in the
        # runner, contract 3.6).
        return 128 + os.WTERMSIG(codex_status)
    return 70


if __name__ == '__main__':
    sys.exit(main())
