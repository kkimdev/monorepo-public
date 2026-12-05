"""Move long-lived sessions out of scope units into child scopes of their own.

Rule: in this user's systemd manager, when a session (the processes sharing a
session ID, created by setsid) other than a scope's main session has lived
MIN_AGE seconds inside a scope unit and its processes hold MIN_RSS_MIB, ask
systemd to start a transient child scope for those processes:

  name      <parent stem>.s<sid>.scope (-<n> appended when taken)
  Slice     the parent's slice
  PartOf    the parent, so stopping the parent stops the child; a parent
            that merely empties leaves the child running, as before the move
  After     the parent
  OOMPolicy copied from the parent
  CollectMode=inactive-or-failed

The scope's main session is the session of its oldest process (the app). The
rule is structural; it names no programs. Left alone:

  - services (a daemon that setsids is already tracked by its service) and
    init.scope (the manager itself); only scopes directly under the manager
    or its slices are scanned, never the inside of another unit
  - scopes with Delegate=yes (containers manage their own subtree)
  - scopes with resource controls (memory.min/low/high/max/swap.max, cpu.max,
    cpu.weight, cpu.idle, or a pids.max other than the manager's
    DefaultTasksMax): the session would escape a budget set on purpose
  - sessions younger than MIN_AGE (most tool calls end well before)
  - sessions smaller than MIN_RSS_MIB (helpers such as crash handlers and
    watchers, which gain nothing from a scope and may check their own
    cgroup); a session is split once it grows past it

Processes move only through systemd (StartTransientUnit with PIDs); cgroup
files are only read. Children forked during a move stay behind ("stragglers"),
and a member that exits before systemd moves it fails the whole call; each
split makes up to ATTEMPTS calls, each with the session's current members
(after a failed call only those at least SETTLED_AGE old), and stragglers go
into a further scope with the same name and -<n> (systemd moves processes
into an existing scope only when it is delegated).
At most MAX_SPLITS_PER_MINUTE sessions are split per minute; a session left
unsplit or incomplete is retried after RETRY_AFTER seconds.

Usage: session-scoper.py [--dry-run]. Each action is one JSON line on stdout
(the journal); --dry-run logs "would-split" and moves nothing.
"""

import collections
import json
import os
import subprocess
import sys
import time
from pathlib import Path

MIN_AGE = 2.0  # seconds a session must live before it is moved
MIN_RSS_MIB = 32  # resident memory a session must hold before it is moved
INTERVAL = 2.0  # seconds between scans; one scan costs ~9 ms CPU
MAX_SPLITS_PER_MINUTE = 60  # steady state is 7-15, startup backlog 60-90
RETRY_AFTER = 10  # seconds before retrying a session whose move failed
RATE_LIMITED_RETRY = 5  # seconds before retrying a rate-limited session
ATTEMPTS = 4  # calls per split; later calls take exited members and stragglers
SETTLED_AGE = 1.0  # seconds; younger members are left to exit or to a later split
MOVE_TIMEOUT = 2.0  # seconds to wait for systemd to move the processes
UNIT_NAME_MAX = 255
CMDLINE_CHARS = 120
CGROUP_ROOT = Path("/sys/fs/cgroup")
PROC_ROOT = Path("/proc")
TICKS = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
# Resource-control files and their unset values; anything else is a budget.
# pids.max is also a budget unless it is "max" or the manager's DefaultTasksMax.
UNSET = {
    "memory.min": "0",
    "memory.low": "0",
    "memory.high": "max",
    "memory.max": "max",
    "memory.swap.max": "max",
    "cpu.max": "max 100000",
    "cpu.weight": "100",
    "cpu.idle": "0",
}


def read(path):
    """Return a small file's text, or None. Raw os calls: a scan reads hundreds."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        chunks = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
        return b"".join(chunks).decode(errors="replace")
    except OSError:
        return None
    finally:
        os.close(fd)


def log(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def scopes(manager):
    """Yield the cgroup paths of scope units in the manager and its slices."""
    try:
        with os.scandir(manager) as entries:
            names = sorted(e.name for e in entries if e.name.endswith((".slice", ".scope")) and e.is_dir())
    except OSError:
        return
    for name in names:
        if name.endswith(".slice"):
            yield from scopes(manager / name)
        elif name != "init.scope":
            yield manager / name


def process(pid):
    """Return (sid, start seconds since boot, comm) or None for a gone or zombie process."""
    stat = read(f"{PROC_ROOT}/{pid}/stat")
    if not stat:
        return None
    try:
        comm = stat[stat.index("(") + 1:stat.rindex(")")]
        fields = stat[stat.rindex(")") + 2:].split()
        # Zombies cannot move; kernel threads (session 0, such as a KVM worker
        # attached to its VM's cgroup) stay where the kernel put them.
        if fields[0] in "ZX" or fields[3] == "0":
            return None
        return int(fields[3]), int(fields[19]) / TICKS, comm
    except (ValueError, IndexError):
        return None


def sessions(scope):
    """Return {sid: [(pid, start, comm)]} for the processes directly in a scope's cgroup."""
    result = collections.defaultdict(list)
    for line in (read(f"{scope}/cgroup.procs") or "").split():
        info = process(int(line))
        if info:
            result[info[0]].append((int(line), info[1], info[2]))
    return result


def candidates(scope, now):
    """Yield (sid, members, age) for non-main sessions in a scope that are at least MIN_AGE old."""
    found = sessions(scope)
    if len(found) < 2:
        return
    main = min(found, key=lambda sid: min(start for _, start, _ in found[sid]))
    for sid, members in sorted(found.items()):
        age = now - min(start for _, start, _ in members)
        if sid != main and age >= MIN_AGE:
            yield sid, members, age


def budgeted(scope, default_tasks_max):
    """Return the first resource control set on a scope, or None."""
    unset = UNSET | {"pids.max": default_tasks_max}
    for name, default in unset.items():
        value = (read(scope / name) or "").strip()
        if value and value not in (default, "max"):
            return f"{name}={value}"
    return None


def unit_properties(unit, names):
    """Return systemd properties of a unit, or of the manager when unit is empty."""
    result = subprocess.run(
        ["systemctl", "--user", "show", *(f"--property={n}" for n in names), "--", *filter(None, [unit])],
        capture_output=True, text=True, timeout=10, check=True,
    ).stdout
    return dict(line.split("=", 1) for line in result.splitlines() if "=" in line)


def moved(pids, scope):
    """True when none of the pids is still directly in the scope's cgroup."""
    remaining = set((read(scope / "cgroup.procs") or "").split())
    return not remaining.intersection(map(str, pids))


def child_name(scope, sid):
    """Return a free child unit name for the session, or None when too long."""
    stem = scope.name[: -len(".scope")]
    for n in range(100):
        name = f"{stem}.s{sid}{f'-{n}' if n else ''}.scope"
        if len(name) > UNIT_NAME_MAX:
            return None
        if not (scope.parent / name).exists():
            return name
    return None


def start_scope(name, scope, pids, oom_policy, description):
    slice_name = scope.parent.name if scope.parent.name.endswith(".slice") else ""
    properties = [
        ("Description", "s", description),
        ("PIDs", "au", len(pids), *pids),
        ("PartOf", "as", 1, scope.name),
        ("After", "as", 1, scope.name),
        ("CollectMode", "s", "inactive-or-failed"),
    ]
    if slice_name:
        properties.append(("Slice", "s", slice_name))
    if oom_policy:
        properties.append(("OOMPolicy", "s", oom_policy))
    args = ["busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
            name, "fail", str(len(properties))]
    for prop in properties:
        args += map(str, prop)
    args.append("0")
    subprocess.run(args, capture_output=True, text=True, timeout=10, check=True)


class Scoper:
    def __init__(self, uid, dry_run):
        self.manager = CGROUP_ROOT / f"user.slice/user-{uid}.slice/user@{uid}.service"
        self.dry_run = dry_run
        self.default_tasks_max = unit_properties("", ["DefaultTasksMax"]).get("DefaultTasksMax", "")
        self.units = {}  # (path, inode) -> (reason to skip or None, OOMPolicy)
        self.retry = {}  # (path, sid) -> monotonic time of the next attempt
        self.reported = set()  # (path, sid) already logged as would-split or rate-limited
        self.splits = collections.deque()  # monotonic times of recent splits

    def unit(self, scope):
        """Return (reason to skip or None, OOMPolicy) for a scope, cached per cgroup instance."""
        try:
            key = (scope, scope.stat().st_ino)
        except OSError:
            return "gone", ""
        if key not in self.units:
            reason, oom_policy = budgeted(scope, self.default_tasks_max), ""
            if not reason:
                try:
                    props = unit_properties(scope.name, ["Delegate", "OOMPolicy"])
                except (OSError, subprocess.SubprocessError) as error:
                    return f"show failed: {error}", ""  # Not cached: asked again next scan.
                reason = "Delegate=yes" if props.get("Delegate") == "yes" else None
                oom_policy = props.get("OOMPolicy", "")
            self.units = {k: v for k, v in self.units.items() if k[0] != scope and k[0].exists()}
            self.units[key] = (reason, oom_policy)
            if reason:
                log("skip-scope", scope=scope.name, reason=reason)
        return self.units[key]

    def scan(self):
        now_boot = time.clock_gettime(time.CLOCK_BOOTTIME)
        now = time.monotonic()
        live = set()
        for scope in scopes(self.manager):
            reason, oom_policy = self.unit(scope)
            if reason:
                continue
            for sid, members, age in candidates(scope, now_boot):
                rss = rss_mib(pid for pid, _, _ in members)
                if rss < MIN_RSS_MIB:
                    continue
                live.add((scope, sid))
                if self.retry.get((scope, sid), 0) <= now:
                    self.split(scope, oom_policy, sid, members, age, rss, now)
        self.retry = {k: v for k, v in self.retry.items() if v > now and k in live}
        self.reported &= live

    def split(self, scope, oom_policy, sid, members, age, rss, now):
        if self.dry_run and (scope, sid) in self.reported:
            return
        leader = next((m for m in members if m[0] == sid), min(members, key=lambda m: m[1]))
        cmdline = (read(PROC_ROOT / str(leader[0]) / "cmdline") or "").replace("\0", " ").strip()
        fields = dict(scope=scope.name, sid=sid, pids=len(members), age=round(age, 1),
                      leader=leader[2], cmd=cmdline[:CMDLINE_CHARS], rss_mib=rss)
        if self.dry_run:
            self.reported.add((scope, sid))
            log("would-split", **fields)
            return
        while self.splits and now - self.splits[0] > 60:
            self.splits.popleft()
        if len(self.splits) >= MAX_SPLITS_PER_MINUTE:
            if (scope, sid) not in self.reported:
                self.reported.add((scope, sid))
                log("rate-limited", **fields)
            self.retry[(scope, sid)] = now + RATE_LIMITED_RETRY
            return
        self.splits.append(now)
        description = f"Session {sid} ({leader[2]}) split from {scope.name}"
        started, units, error, everyone = time.monotonic(), [], "", True
        # A member that exits before systemd moves it fails the whole call, and
        # children forked during a move stay behind. So each attempt re-reads
        # the session; after a failure it takes only settled members.
        for _ in range(ATTEMPTS):
            members = sessions(scope).get(sid, [])
            pids = [pid for pid, _, _ in members] if everyone else settled(members)
            if not pids:
                break
            name = child_name(scope, sid)
            if not name:
                error = "no free unit name"
                break
            try:
                start_scope(name, scope, pids, oom_policy, description)
            except (OSError, subprocess.SubprocessError) as failure:
                error, everyone = (getattr(failure, "stderr", "") or str(failure)).strip(), False
                continue
            units.append(name)
            everyone = True
            deadline = time.monotonic() + MOVE_TIMEOUT
            while not moved(pids, scope) and time.monotonic() < deadline:
                time.sleep(0.01)
        left = len(sessions(scope).get(sid, []))
        ms = round((time.monotonic() - started) * 1000)
        if left or not units:
            self.retry[(scope, sid)] = now + RETRY_AFTER
            log("split-failed" if not units else "split-incomplete", units=units, left=left,
                reason=error, ms=ms, **fields)
        else:
            log("split", units=units, ms=ms, **fields)


def settled(members):
    """Return the pids of members at least SETTLED_AGE old.

    Short-lived children (a build's compiler runs) exit during the call and
    fail it; they end soon, and any that live on are split later.
    """
    now = time.clock_gettime(time.CLOCK_BOOTTIME)
    return [pid for pid, start, _ in members if now - start >= SETTLED_AGE]


def rss_mib(pids):
    total = 0
    for pid in pids:
        statm = read(f"{PROC_ROOT}/{pid}/statm")
        if statm:
            total += int(statm.split()[1]) * PAGE
    return round(total / 2**20)


def main(argv):
    dry_run = "--dry-run" in argv[1:]
    scoper = Scoper(os.getuid(), dry_run)
    log("start", dry_run=dry_run, min_age=MIN_AGE, min_rss_mib=MIN_RSS_MIB, interval=INTERVAL,
        max_splits_per_minute=MAX_SPLITS_PER_MINUTE, default_tasks_max=scoper.default_tasks_max)
    next_time = time.monotonic()
    while True:
        try:
            scoper.scan()
        except Exception as error:  # One bad scan must not stop the daemon.
            log("error", reason=f"{type(error).__name__}: {error}")
        # After an overrun (a long split, suspend) keep the cadence from now.
        now = time.monotonic()
        next_time = max(next_time + INTERVAL, now)
        time.sleep(next_time - now)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
