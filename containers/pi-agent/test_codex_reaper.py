"""Unit tests for codex-reaper.py's pure pid-selection logic.

No real /proc, no real signals, no real fork/exec here -- descendant_tree_pids
and kill_and_reap_descendants both take listdir_fn/open_fn/kill_fn/waitpid_fn
injection points precisely so this file can exercise the selection logic
(which pids are considered part of codex's own tree) without touching a
real process tree. The real subreaper/process-group/priming-line mechanics
can only be proven inside an actual Linux container (see the contract's
own report for that real-WSL measurement); this file is the hermetic half.

Contract: docs/ai-capability-gap-plan-20261204/CODEX-PILOT-CONTRACT.md
section 2.6 (known-limitation item 3), third review items 1 and 4.
"""
import importlib.util
import unittest
from pathlib import Path


def _load_codex_reaper():
    path = Path(__file__).resolve().parent / 'codex-reaper.py'
    spec = importlib.util.spec_from_file_location('pi_agent_codex_reaper', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


codex_reaper = _load_codex_reaper()


def fake_stat_line(ppid):
    """Matches the real /proc/<pid>/stat shape read_ppid() parses: state
    field, then ppid, after the last ')' that closes the comm field."""
    return f'1 (name) S {ppid} 0 0 0 0 0 0 0 0 0 0 0 0 0 0'


def make_fs(stats):
    """stats: {pid: ppid}. Returns (listdir_fn, open_fn) reading from an
    in-memory dict shaped like fake_stat_line()."""
    lines = {pid: fake_stat_line(ppid) for pid, ppid in stats.items()}

    def listdir_fn(path):
        assert path == '/proc'
        return [str(pid) for pid in lines]

    class FakeFile:
        def __init__(self, text):
            self.text = text

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self.text

    def open_fn(path, mode='r'):
        pid = int(path.removeprefix('/proc/').removesuffix('/stat'))
        if pid not in lines:
            raise OSError(f'no such pid: {pid}')
        return FakeFile(lines[pid])

    return listdir_fn, open_fn


class DescendantTreePidsTests(unittest.TestCase):
    def test_finds_the_whole_tree_rooted_at_a_single_root(self):
        # 10 (codex) -> 20 -> 30 (a backgrounded setsid chain reparented
        # under 10's own subtree).
        listdir_fn, open_fn = make_fs({10: 1, 20: 10, 30: 20})
        result = codex_reaper.descendant_tree_pids(10, listdir_fn, open_fn)
        self.assertEqual(sorted(result), [20, 30])

    def test_sibling_subtree_is_never_included(self):
        # Third review item 4's own scenario: a concurrent `docker exec`
        # session (40 -> 50) that never descends from codex's pid (10) at
        # all must never be found by the walk rooted at 10.
        listdir_fn, open_fn = make_fs({10: 1, 20: 10, 30: 20, 40: 1, 50: 40})
        result = codex_reaper.descendant_tree_pids(10, listdir_fn, open_fn)
        self.assertEqual(sorted(result), [20, 30])
        self.assertNotIn(40, result)
        self.assertNotIn(50, result)

    def test_root_pid_itself_is_never_in_the_result(self):
        listdir_fn, open_fn = make_fs({10: 1, 20: 10})
        result = codex_reaper.descendant_tree_pids(10, listdir_fn, open_fn)
        self.assertNotIn(10, result)

    def test_accepts_a_set_of_multiple_roots(self):
        # Real-container bug this review caught and fixed: a setsid-
        # detached orphan's ppid becomes the *reaper's own pid* the
        # instant its original parent (under codex_pid's tree) exits --
        # not anything still under codex_pid's own subtree. A caller that
        # needs both subtrees (codex_pid's own, plus anything reparented
        # straight onto the reaper) passes a set of roots.
        listdir_fn, open_fn = make_fs({10: 1, 20: 10, 99: 1, 40: 1, 50: 40})
        result = codex_reaper.descendant_tree_pids({10, 99}, listdir_fn, open_fn)
        self.assertEqual(sorted(result), [20])
        self.assertNotIn(99, result)  # a root, never in its own result
        self.assertNotIn(40, result)  # unrelated sibling subtree
        self.assertNotIn(50, result)

    def test_orphan_reparented_directly_onto_a_second_root_is_found(self):
        # The exact shape the real bug exposed: 20's original parent (10,
        # "codex") already exited and was reaped, so 20's ppid is now 99
        # ("the reaper's own pid"), not 10. A walk rooted only at {10}
        # misses it; rooted at {10, 99} it is found.
        listdir_fn, open_fn = make_fs({99: 1, 20: 99})
        self.assertEqual(codex_reaper.descendant_tree_pids(10, listdir_fn, open_fn), [])
        self.assertEqual(codex_reaper.descendant_tree_pids({10, 99}, listdir_fn, open_fn), [20])

    def test_no_descendants_at_all_is_an_empty_list(self):
        listdir_fn, open_fn = make_fs({10: 1, 40: 1})
        result = codex_reaper.descendant_tree_pids(10, listdir_fn, open_fn)
        self.assertEqual(result, [])

    def test_unreadable_proc_returns_empty_list_not_an_error(self):
        def listdir_fn(path):
            raise OSError('EACCES')
        result = codex_reaper.descendant_tree_pids(10, listdir_fn, lambda *a: None)
        self.assertEqual(result, [])

    def test_a_pid_that_disappears_between_listdir_and_open_is_skipped(self):
        listdir_fn, open_fn = make_fs({10: 1, 20: 10})

        def flaky_open(path, mode='r'):
            if path == '/proc/20/stat':
                raise OSError('ESRCH')
            return open_fn(path, mode)
        result = codex_reaper.descendant_tree_pids(10, listdir_fn, flaky_open)
        self.assertEqual(result, [])


class KillAndReapDescendantsTests(unittest.TestCase):
    def test_kills_codex_tree_and_the_reaper_reparented_orphan_never_a_sibling_subtree(self):
        # codex_pid=10 already exited (not listed in /proc at all, as it
        # would be after the main waitpid() loop reaps it); 20 is still
        # under 10's own old subtree; 25 is the real-bug shape -- an
        # orphan whose ppid is now own_pid (99, the reaper itself)
        # because its original parent already exited. 40 -> 50 is an
        # unrelated sibling subtree (docker exec) that must survive.
        listdir_fn, open_fn = make_fs({99: 1, 20: 10, 25: 99, 40: 1, 50: 40})
        killed = []
        waited = []
        result = codex_reaper.kill_and_reap_descendants(
            10, 99, listdir_fn, open_fn,
            kill_fn=lambda pid, sig: killed.append((pid, sig)),
            waitpid_fn=lambda targeted: waited.append(sorted(targeted)),
        )
        self.assertEqual(sorted(result), [10, 20, 25])
        self.assertEqual(sorted(killed), [(10, 9), (20, 9), (25, 9)])
        self.assertNotIn(99, [pid for pid, _ in killed], 'the reaper must never kill itself')
        self.assertNotIn(40, [pid for pid, _ in killed])
        self.assertNotIn(50, [pid for pid, _ in killed])
        self.assertEqual(waited, [[10, 20, 25]])

    def test_own_pid_is_never_a_kill_target_even_if_it_would_otherwise_match(self):
        listdir_fn, open_fn = make_fs({99: 1})
        killed = []
        result = codex_reaper.kill_and_reap_descendants(
            10, 99, listdir_fn, open_fn,
            kill_fn=lambda pid, sig: killed.append(pid),
            waitpid_fn=lambda targeted: None,
        )
        self.assertNotIn(99, killed)
        self.assertNotIn(99, result)

    def test_no_descendants_and_codex_already_gone_never_calls_waitpid_fn(self):
        listdir_fn, open_fn = make_fs({99: 1})

        def flaky_kill(pid, sig):
            raise ProcessLookupError('codex_pid already reaped')
        result = codex_reaper.kill_and_reap_descendants(
            10, 99, listdir_fn, open_fn,
            kill_fn=flaky_kill,
            waitpid_fn=lambda targeted: self.fail('must not wait on an empty target list'),
        )
        self.assertEqual(result, [])

    def test_a_kill_failing_for_one_pid_already_gone_does_not_stop_the_rest(self):
        listdir_fn, open_fn = make_fs({99: 1, 20: 10, 30: 10})

        def flaky_kill(pid, sig):
            if pid == 20:
                raise ProcessLookupError('already gone')

        result = codex_reaper.kill_and_reap_descendants(
            10, 99, listdir_fn, open_fn, kill_fn=flaky_kill, waitpid_fn=lambda targeted: None,
        )
        self.assertEqual(sorted(result), [10, 30])


class ReadPpidTests(unittest.TestCase):
    def test_parses_ppid_from_a_comm_field_containing_parens_and_spaces(self):
        class FakeFile:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return '1 (my (weird) name) S 42 0 0 0 0 0 0 0 0 0 0 0 0 0 0'

        self.assertEqual(codex_reaper.read_ppid(1, open_fn=lambda *a: FakeFile()), 42)

    def test_missing_pid_returns_none(self):
        def open_fn(path, mode='r'):
            raise OSError('ESRCH')
        self.assertIsNone(codex_reaper.read_ppid(999, open_fn=open_fn))


if __name__ == '__main__':
    unittest.main()


class EnsureOwnSessionTests(unittest.TestCase):
    # Real-container bug: codex-host.mjs spawns the reaper with detached:true
    # (already setsid), so an unconditional os.setsid() raised EPERM.
    def test_already_session_leader_does_not_call_setsid(self):
        calls = []
        codex_reaper.ensure_own_session(getpid=lambda: 42, getsid=lambda pid: 42, setsid=lambda: calls.append(1))
        self.assertEqual(calls, [])

    def test_not_session_leader_calls_setsid_once(self):
        calls = []
        codex_reaper.ensure_own_session(getpid=lambda: 42, getsid=lambda pid: 7, setsid=lambda: calls.append(1))
        self.assertEqual(calls, [1])
