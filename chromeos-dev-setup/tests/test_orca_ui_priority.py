"""Check orca-ui-priority against a fake /proc and cgroup tree."""

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "orca-ui-priority.py"
SPEC = importlib.util.spec_from_file_location("orca_ui_priority", SCRIPT)
PRIO = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PRIO)

UID = 1000
USER = f"user.slice/user-{UID}.slice/user@{UID}.service"
ORCA = "/nix/store/x-orca-1.0/lib/Orca/orca-ide"
UI_ENV = b"HOME=/home/u\0PATH=/bin\0"
NODE_ENV = b"HOME=/home/u\0ELECTRON_RUN_AS_NODE=1\0"


class PriorityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.proc = base / "proc"
        self.cg = base / "cgroup"
        self.patch("PROC_ROOT", self.proc)
        self.patch("CGROUP_ROOT", self.cg)
        self.patch("attach", self.fake_attach)
        self.patch("busctl", self.fake_busctl)
        self.patch("log", lambda msg: None)
        self.busctl_calls = []
        self.root = self.cg / USER
        self.guard = PRIO.Guard(self.root)
        self.app_scope = f"{USER}/app.slice/app-orca-1.scope"

    def tearDown(self):
        self.tmp.cleanup()

    def patch(self, name, value):
        old = getattr(PRIO, name)
        setattr(PRIO, name, value)
        self.addCleanup(setattr, PRIO, name, old)

    def cgroup(self, rel, pids=()):
        d = self.cg / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / "cgroup.procs").write_text("".join(f"{p}\n" for p in pids))
        return d

    def members(self, d):
        return PRIO.procs(d)

    def process(self, pid, exe, env, cgroup):
        d = self.proc / str(pid)
        d.mkdir(parents=True)
        os.symlink(exe, d / "exe")
        (d / "environ").write_bytes(env)
        (d / "cgroup").write_text(f"0::/{cgroup}\n")
        self.cgroup(cgroup, self.members(self.cg / cgroup) + [pid])

    def fake_attach(self, cgdir, pid):
        """What the kernel does: leave the old cgroup, join the new one."""
        old = self.cg / (self.proc / str(pid) / "cgroup").read_text()[4:].strip()
        (old / "cgroup.procs").write_text("".join(f"{p}\n" for p in self.members(old) if p != pid))
        (cgdir / "cgroup.procs").write_text("".join(f"{p}\n" for p in self.members(cgdir) + [pid]))
        (self.proc / str(pid) / "cgroup").write_text(f"0::/{cgdir.relative_to(self.cg)}\n")

    def fake_busctl(self, *args):
        """StartTransientUnit: create the scope's cgroup and move the PIDs."""
        self.busctl_calls.append(args)
        scope, slice_ = args[6], args[14]
        count = int(args[17])
        pids = [int(p) for p in args[18:18 + count]]
        target = self.cgroup(f"{USER}/{slice_}/{scope}")
        for pid in pids:
            self.fake_attach(target, pid)
        return type("R", (), {"returncode": 0, "stderr": ""})()

    def test_is_ui(self):
        self.process(10, ORCA, UI_ENV, self.app_scope)
        self.process(11, ORCA, NODE_ENV, self.app_scope)
        self.process(12, ORCA, b"ELECTRON_RUN_AS_NODE=1\0", self.app_scope)
        self.process(13, "/nix/store/y-claude/bin/claude", UI_ENV, self.app_scope)
        self.assertIs(PRIO.is_ui(10), True)
        self.assertIs(PRIO.is_ui(11), False)
        self.assertIs(PRIO.is_ui(12), False)
        self.assertIs(PRIO.is_ui(13), False)
        self.assertIsNone(PRIO.is_ui(99))

    def test_manager_root(self):
        (self.proc / "self").mkdir(parents=True)
        (self.proc / "self" / "cgroup").write_text(f"0::/{USER}/app.slice/orca-ui-priority.service\n")
        self.assertEqual(PRIO.manager_root(UID), self.root)
        (self.proc / "self" / "cgroup").write_text("0::/system.slice/x.service\n")
        with self.assertRaises(SystemExit):
            PRIO.manager_root(UID)

    def test_find_creates_ui_scope_with_only_ui_processes(self):
        self.process(10, ORCA, UI_ENV, self.app_scope)                   # main
        self.process(11, ORCA, UI_ENV, f"{USER}/app.slice/cros-garcon.service")  # renderer
        self.process(12, ORCA, NODE_ENV, self.app_scope)                 # Node helper
        self.process(13, "/bin/claude", UI_ENV, self.app_scope)          # agent
        self.process(14, ORCA, UI_ENV, "system.slice/other.service")     # outside the manager
        self.assertEqual(self.guard.find(), PRIO.FIND_IDLE)
        self.assertEqual(sorted(self.members(self.guard.ui_dir)), [10, 11])
        self.assertEqual(len(self.busctl_calls), 1)
        self.assertEqual(self.busctl_calls[0][6:7] + self.busctl_calls[0][14:15], ("orcaui.scope", "orcaui.slice"))
        self.assertEqual(sorted(self.members(self.cg / self.app_scope)), [12, 13])

    def test_find_without_orca_retries_soon(self):
        self.process(13, "/bin/claude", UI_ENV, self.app_scope)
        self.assertEqual(self.guard.find(), PRIO.FIND_EMPTY)
        self.assertEqual(self.busctl_calls, [])

    def test_find_adds_to_existing_scope_without_busctl(self):
        self.cgroup(f"{USER}/orcaui.slice/orcaui.scope")
        self.process(10, ORCA, UI_ENV, f"{USER}/orcaui.slice/orcaui.scope")
        self.process(11, ORCA, UI_ENV, self.app_scope)
        self.guard.find()
        self.assertEqual(sorted(self.members(self.guard.ui_dir)), [10, 11])
        self.assertEqual(self.busctl_calls, [])

    def test_evict_moves_children_to_work_scope(self):
        ui = f"{USER}/orcaui.slice/orcaui.scope"
        self.process(10, ORCA, UI_ENV, ui)
        self.process(20, "/bin/claude", UI_ENV, ui)        # agent forked by main
        self.process(21, ORCA, NODE_ENV, ui)               # Node helper forked by main
        self.guard.evict()                                 # creates orca-work.scope
        self.assertEqual(self.members(self.guard.ui_dir), [10])
        self.assertEqual(sorted(self.members(self.guard.work_dir)), [20, 21])
        self.assertEqual(self.busctl_calls[0][6:7] + self.busctl_calls[0][14:15], ("orca-work.scope", "app.slice"))
        self.process(22, "/bin/rustc", UI_ENV, ui)         # later: existing scope, no busctl
        self.guard.evict()
        self.assertEqual(sorted(self.members(self.guard.work_dir)), [20, 21, 22])
        self.assertEqual(len(self.busctl_calls), 1)

    def test_release_returns_ui_to_normal_priority(self):
        ui = f"{USER}/orcaui.slice/orcaui.scope"
        self.process(10, ORCA, UI_ENV, ui)
        self.process(11, ORCA, UI_ENV, ui)
        self.cgroup(f"{USER}/app.slice/orca-work.scope")
        self.guard.release()
        self.assertEqual(self.members(self.guard.ui_dir), [])
        self.assertEqual(sorted(self.members(self.guard.work_dir)), [10, 11])


if __name__ == "__main__":
    unittest.main()
