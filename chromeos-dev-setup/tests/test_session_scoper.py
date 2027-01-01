"""Check the session scoper against a fake /proc and cgroup tree."""

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock


SCOPER_FILE = Path(__file__).resolve().parents[1] / "session-scoper.py"
SPEC = importlib.util.spec_from_file_location("session_scoper", SCOPER_FILE)
SCOPER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SCOPER)

UID = 1000
USER = f"user.slice/user-{UID}.slice/user@{UID}.service"
TICKS = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
MANAGER = {"DefaultTasksMax": "52674"}


class ScoperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proc = self.root / "proc"
        self.cgroup = self.root / "cgroup"
        self.manager = self.cgroup / USER
        self.patch("PROC_ROOT", self.proc)
        self.patch("CGROUP_ROOT", self.cgroup)
        self.calls = []
        self.fail_calls = 0

    def tearDown(self):
        self.tmp.cleanup()

    def patch(self, name, value):
        original = getattr(SCOPER, name)
        setattr(SCOPER, name, value)
        self.addCleanup(setattr, SCOPER, name, original)

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def add_scope(self, name, **files):
        path = self.manager / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "cgroup.procs").write_text("")
        for key, value in files.items():
            (path / key.replace("_", ".", 1)).write_text(value + "\n")
        return path

    def add_process(self, pid, sid, age, scope, state="S", comm="proc", rss_mib=64):
        start = (time.clock_gettime(time.CLOCK_BOOTTIME) - age) * TICKS
        fields = [state, 1, pid, sid, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, int(start)]
        self.write(self.proc / str(pid) / "stat", f"{pid} ({comm}) " + " ".join(map(str, fields)) + " 0\n")
        self.write(self.proc / str(pid) / "statm", f"0 {rss_mib * 2**20 // PAGE} 0 0 0 0 0\n")
        self.write(self.proc / str(pid) / "cmdline", f"{comm}\0--flag\0")
        with open(scope / "cgroup.procs", "a") as stream:
            stream.write(f"{pid}\n")

    def procs(self, scope):
        return sorted(int(p) for p in (scope / "cgroup.procs").read_text().split())

    def fake_start(self, name, scope, pids, oom_policy, description):
        """Stand in for systemd: create the child cgroup and move the pids."""
        self.calls.append((name, scope.name, sorted(pids), oom_policy))
        if self.fail_calls:
            self.fail_calls -= 1
            raise subprocess.CalledProcessError(1, "busctl", stderr="Call failed: No such process")
        child = scope.parent / name
        child.mkdir()
        (child / "cgroup.procs").write_text("".join(f"{p}\n" for p in pids))
        left = [p for p in self.procs(scope) if p not in pids]
        (scope / "cgroup.procs").write_text("".join(f"{p}\n" for p in left))

    def scoper(self, dry_run=False):
        with mock.patch.object(SCOPER, "unit_properties", return_value=MANAGER):
            return SCOPER.Scoper(UID, dry_run)

    def run_scan(self, scoper, properties=None):
        props = properties or {"Delegate": "no", "OOMPolicy": "stop"}
        out = io.StringIO()
        with mock.patch.object(SCOPER, "start_scope", self.fake_start), \
                mock.patch.object(SCOPER, "unit_properties", return_value=props), redirect_stdout(out):
            scoper.scan()
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_scopes_walk_slices_only(self):
        self.add_scope("app.slice/app-x.scope")
        self.add_scope("app.slice/app-x.scope/inner.scope")
        self.add_scope("app.slice/a.service/b.scope")
        self.add_scope("a.slice/b.slice/c.scope")
        self.add_scope("top.scope")
        self.add_scope("init.scope")
        found = [p.relative_to(self.manager).as_posix() for p in SCOPER.scopes(self.manager)]
        self.assertEqual(found, ["a.slice/b.slice/c.scope", "app.slice/app-x.scope", "top.scope"])

    def test_candidates_skip_main_young_zombie_and_kernel_sessions(self):
        scope = self.add_scope("app.slice/app.scope")
        self.add_process(10, 5, 100, scope)  # main session: the oldest process, leader elsewhere
        self.add_process(11, 5, 90, scope)
        self.add_process(20, 20, 50, scope)  # long-lived session
        self.add_process(21, 20, 0.1, scope)  # its young child counts with it
        self.add_process(30, 30, 0.5, scope)  # too young
        self.add_process(40, 40, 50, scope, state="Z")
        self.add_process(50, 0, 50, scope)  # kernel thread attached to the cgroup
        found = list(SCOPER.candidates(scope, time.clock_gettime(time.CLOCK_BOOTTIME)))
        self.assertEqual([(sid, sorted(p for p, _, _ in m)) for sid, m, _ in found], [(20, [20, 21])])

    def test_single_session_scope_has_no_candidates(self):
        scope = self.add_scope("app.slice/app.scope")
        self.add_process(10, 10, 100, scope)
        self.add_process(11, 10, 50, scope)
        self.assertEqual(list(SCOPER.candidates(scope, time.clock_gettime(time.CLOCK_BOOTTIME))), [])

    def test_budgeted_scopes_are_reported(self):
        plain = self.add_scope("p.scope", memory_max="max", memory_min="0", cpu_weight="100", pids_max="52674")
        capped = self.add_scope("c.scope", memory_max="7516192768")
        idle = self.add_scope("i.scope", cpu_weight="0", cpu_idle="1")
        tasks = self.add_scope("t.scope", pids_max="512")
        self.assertIsNone(SCOPER.budgeted(plain, "52674"))
        self.assertEqual(SCOPER.budgeted(capped, "52674"), "memory.max=7516192768")
        self.assertEqual(SCOPER.budgeted(idle, "52674"), "cpu.weight=0")
        self.assertEqual(SCOPER.budgeted(tasks, "52674"), "pids.max=512")

    def test_child_name_appends_counter_when_taken(self):
        scope = self.add_scope("app.slice/app-x.scope")
        self.assertEqual(SCOPER.child_name(scope, 42), "app-x.s42.scope")
        self.add_scope("app.slice/app-x.s42.scope")
        self.assertEqual(SCOPER.child_name(scope, 42), "app-x.s42-1.scope")
        self.patch("UNIT_NAME_MAX", 10)
        self.assertIsNone(SCOPER.child_name(scope, 42))

    def test_start_scope_call(self):
        scope = self.add_scope("app.slice/app-x.scope")
        with mock.patch.object(SCOPER.subprocess, "run") as run:
            SCOPER.start_scope("app-x.s7.scope", scope, [7, 8], "stop", "Session 7")
        args = run.call_args.args[0]
        self.assertEqual(args[:11], [
            "busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
            "app-x.s7.scope", "fail", "7",
        ])
        body = " ".join(args[11:])
        for expected in ("Description s Session 7", "PIDs au 2 7 8", "PartOf as 1 app-x.scope",
                         "After as 1 app-x.scope", "CollectMode s inactive-or-failed",
                         "Slice s app.slice", "OOMPolicy s stop"):
            self.assertIn(expected, body)
        self.assertEqual(args[-1], "0")

    def test_split_moves_session_and_copies_oom_policy(self):
        scope = self.add_scope("app.slice/app.scope")
        self.add_process(10, 10, 100, scope)
        self.add_process(20, 20, 5, scope, comm="sleep")
        self.add_process(21, 20, 3, scope)
        events = self.run_scan(self.scoper())
        self.assertEqual(self.calls, [("app.s20.scope", "app.scope", [20, 21], "stop")])
        self.assertEqual(self.procs(scope), [10])
        self.assertEqual([e["event"] for e in events], ["split"])
        self.assertEqual(events[0]["units"], ["app.s20.scope"])
        self.assertEqual(events[0]["leader"], "sleep")

    def test_dry_run_reports_once_and_moves_nothing(self):
        scope = self.add_scope("app.slice/app.scope")
        self.add_process(10, 10, 100, scope)
        self.add_process(20, 20, 5, scope)
        scoper = self.scoper(dry_run=True)
        events = self.run_scan(scoper) + self.run_scan(scoper)
        self.assertEqual([e["event"] for e in events], ["would-split"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.procs(scope), [10, 20])

    def test_delegated_and_budgeted_scopes_are_left_alone(self):
        delegated = self.add_scope("app.slice/d.scope")
        capped = self.add_scope("app.slice/c.scope", memory_high="1073741824")
        for scope in (delegated, capped):
            self.add_process(10 + len(scope.name), 1, 100, scope)
            self.add_process(20 + len(scope.name), 20 + len(scope.name), 5, scope)
        events = self.run_scan(self.scoper(), {"Delegate": "yes", "OOMPolicy": "stop"})
        self.assertEqual(self.calls, [])
        self.assertEqual(sorted(e["reason"] for e in events if e["event"] == "skip-scope"),
                         ["Delegate=yes", "memory.high=1073741824"])

    def test_failed_call_retries_with_settled_members(self):
        scope = self.add_scope("app.slice/app.scope")
        self.add_process(10, 10, 100, scope)
        self.add_process(20, 20, 5, scope)
        self.add_process(21, 20, 0.2, scope)  # a short-lived child, as if it exited mid-call
        self.fail_calls = 1
        events = self.run_scan(self.scoper())
        # All members, then settled ones after the failure, then the rest again.
        self.assertEqual([c[2] for c in self.calls], [[20, 21], [20], [21]])
        self.assertEqual(events[0]["units"], ["app.s20.scope", "app.s20-1.scope"])
        self.assertEqual(self.procs(scope), [10])

    def test_failed_split_backs_off(self):
        scope = self.add_scope("app.slice/app.scope")
        self.add_process(10, 10, 100, scope)
        self.add_process(20, 20, 5, scope)
        self.fail_calls = SCOPER.ATTEMPTS
        scoper = self.scoper()
        events = self.run_scan(scoper)
        self.assertEqual(len(self.calls), SCOPER.ATTEMPTS)
        self.assertEqual((events[0]["event"], events[0]["left"]), ("split-failed", 1))
        self.calls.clear()
        self.run_scan(scoper)  # within RETRY_AFTER: no new attempt
        self.assertEqual(self.calls, [])

    def test_stragglers_go_to_a_numbered_scope(self):
        scope = self.add_scope("app.slice/app.scope")
        self.add_process(10, 10, 100, scope)
        self.add_process(20, 20, 5, scope)
        real_start = self.fake_start

        def start_with_fork(name, scope_, pids, oom_policy, description):
            real_start(name, scope_, pids, oom_policy, description)
            if len(self.calls) == 1:  # a child forked while systemd moved the session
                self.add_process(22, 20, 0.01, scope_)

        with mock.patch.object(self, "fake_start", start_with_fork):
            events = self.run_scan(self.scoper())
        self.assertEqual([c[0] for c in self.calls], ["app.s20.scope", "app.s20-1.scope"])
        self.assertEqual(events[0]["units"], ["app.s20.scope", "app.s20-1.scope"])
        self.assertEqual(self.procs(scope), [10])

    def test_small_sessions_wait_until_they_grow(self):
        scope = self.add_scope("app.slice/app.scope")
        self.add_process(10, 10, 100, scope)
        self.add_process(20, 20, 50, scope, rss_mib=2)  # a watcher or crash handler
        scoper = self.scoper()
        self.assertEqual(self.run_scan(scoper), [])
        self.add_process(21, 20, 3, scope, rss_mib=40)  # the session grows
        self.assertEqual([e["event"] for e in self.run_scan(scoper)], ["split"])
        self.assertEqual(self.procs(scope), [10])

    def test_rate_limit(self):
        self.patch("MAX_SPLITS_PER_MINUTE", 1)
        scope = self.add_scope("app.slice/app.scope")
        self.add_process(10, 10, 100, scope)
        self.add_process(20, 20, 5, scope)
        self.add_process(30, 30, 5, scope)
        events = self.run_scan(self.scoper())
        self.assertEqual([e["event"] for e in events], ["split", "rate-limited"])
        self.assertEqual(self.procs(scope), [10, 30])


if __name__ == "__main__":
    unittest.main()
