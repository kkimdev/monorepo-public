"""orca-ui-priority: give the Orca UI CPU priority over what Orca launches.

Orca's chat agents are forked by its main process, so they and every build
they run share Orca's cgroup; under a full CPU the UI waits behind them. This
service keeps Orca's UI processes (the `orca-ide` binary - main, renderer,
GPU, zygotes, utilities - minus its Node helpers, which run with
ELECTRON_RUN_AS_NODE) in orcaui.scope under orcaui.slice, whose CPUWeight
home.nix sets. Anything else that lands there (agents, their builds, Node
helpers) moves to orca-work.scope under app.slice, which has the default
weight, as Orca's own scope does. Nothing outside Orca's processes is touched.

It never forks in the steady state: it reads /proc and cgroupfs directly and
runs busctl only to create a scope. Every second it checks the UI scope; it
looks for UI processes outside it every 30 s, or every 5 s while the scope is
absent (Orca not running or restarted). On stop, the UI processes move to
orca-work.scope, i.e. back to normal priority.
"""

import os
from pathlib import Path
import signal
import subprocess
import sys
import time

PROC_ROOT = Path("/proc")
CGROUP_ROOT = Path("/sys/fs/cgroup")
ORCA_EXE_SUFFIX = "/lib/Orca/orca-ide"
NODE_MARKER = b"\0ELECTRON_RUN_AS_NODE="

UI_SLICE, UI_SCOPE = "orcaui.slice", "orcaui.scope"
WORK_SLICE, WORK_SCOPE = "app.slice", "orca-work.scope"
TICK = 1.0
FIND_IDLE = 30.0
FIND_EMPTY = 5.0


def log(msg):
    print(msg, flush=True)


def cgroup_of(pid):
    """Absolute cgroupfs directory of pid, or None if it is gone."""
    try:
        text = (PROC_ROOT / str(pid) / "cgroup").read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("0::"):
            return CGROUP_ROOT / line[3:].lstrip("/")
    return None


def manager_root(uid):
    """cgroupfs directory of this user's systemd manager (user@UID.service)."""
    path = cgroup_of("self")
    marker = f"user@{uid}.service"
    parts = path.parts if path else ()
    if marker not in parts:
        raise SystemExit(f"not running under {marker}: {path}")
    return Path(*parts[: parts.index(marker) + 1])


def is_ui(pid):
    """True for Orca's own Electron process, False otherwise, None if gone."""
    try:
        if not os.readlink(PROC_ROOT / str(pid) / "exe").endswith(ORCA_EXE_SUFFIX):
            return False
        environ = (PROC_ROOT / str(pid) / "environ").read_bytes()
    except OSError:
        return None
    return NODE_MARKER not in b"\0" + environ


def procs(cgdir):
    try:
        return [int(x) for x in (cgdir / "cgroup.procs").read_text().split()]
    except OSError:
        return []


def attach(cgdir, pid):
    """Move one process into cgdir (the kernel moves all its threads)."""
    (cgdir / "cgroup.procs").write_text(str(pid))


def busctl(*args):
    return subprocess.run(["busctl", "--user", *args], capture_output=True, text=True)


def start_scope(scope, slice_, pids):
    """Create a transient scope holding pids (systemd moves them)."""
    r = busctl("call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
               "org.freedesktop.systemd1.Manager", "StartTransientUnit",
               "ssa(sv)a(sa(sv))", scope, "fail", "3",
               "Description", "s", f"orca-ui-priority: {scope}",
               "Slice", "s", slice_,
               "PIDs", "au", str(len(pids)), *map(str, pids), "0")
    if r.returncode:
        log(f"creating {scope} failed: {r.stderr.strip()}")
    return r.returncode == 0


class Guard:
    def __init__(self, root):
        self.root = root
        self.ui_dir = root / UI_SLICE / UI_SCOPE
        self.work_dir = root / WORK_SLICE / WORK_SCOPE

    def move(self, pids, cgdir, scope, slice_):
        """Move pids into cgdir, creating its scope when absent; count moved."""
        if not pids:
            return 0
        if not cgdir.is_dir():
            if not start_scope(scope, slice_, pids):
                return 0
            for _ in range(20):  # systemd creates the cgroup asynchronously
                if cgdir.is_dir():
                    break
                time.sleep(0.05)
            return len(pids)
        moved = 0
        for pid in pids:
            try:
                attach(cgdir, pid)
                moved += 1
            except OSError:
                pass  # exited, or not ours to move
        return moved

    def ui_outside(self):
        """UI processes under this user's manager but not in the UI scope."""
        inside = set(procs(self.ui_dir))
        found = []
        for entry in PROC_ROOT.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in inside or not is_ui(pid):
                continue
            cg = cgroup_of(pid)
            if cg and self.root in cg.parents:
                found.append(pid)
        return found

    def find(self):
        n = self.move(self.ui_outside(), self.ui_dir, UI_SCOPE, UI_SLICE)
        if n:
            log(f"prioritized {n} Orca UI processes")
        return FIND_IDLE if self.ui_dir.is_dir() else FIND_EMPTY

    def evict(self):
        others = [p for p in procs(self.ui_dir) if is_ui(p) is False]
        n = self.move(others, self.work_dir, WORK_SCOPE, WORK_SLICE)
        if n:
            log(f"moved {n} non-UI processes to normal priority")

    def release(self):
        n = self.move(procs(self.ui_dir), self.work_dir, WORK_SCOPE, WORK_SLICE)
        log(f"stopping: returned {n} UI processes to normal priority")


def main():
    guard = Guard(manager_root(os.getuid()))

    def stop(*_):
        guard.release()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log(f"watching {guard.ui_dir}; others go to {guard.work_dir}")
    next_find = 0.0
    while True:
        if time.monotonic() >= next_find:
            next_find = time.monotonic() + guard.find()
        guard.evict()
        time.sleep(TICK)


if __name__ == "__main__":
    main()
