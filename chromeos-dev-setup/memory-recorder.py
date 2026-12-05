"""Record memory use per cgroup every 10 seconds, for replaying incidents.

Each sample is one JSON line in ~/.local/state/memory-recorder/<date>.jsonl,
fsynced so the minutes before an abrupt VM stop survive. Finished days are
gzipped (read them with `zcat -f *.jsonl*`) and kept for RETAIN_DAYS.

Record fields (sizes in MiB, PSI avg10 in percent):

  v        schema version (1)
  t        Unix time
  boot     first 8 hex digits of the boot ID
  mem      {"avail": MemAvailable, "anon": AnonPages,
            "balloon": balloon_inflate - balloon_deflate}
  psi      [some, full] from /proc/pressure/memory
  cg       {cgroup: [current, anon, file, shmem, psi some, psi full]}:
           "~" is user@<uid>.service; its slices, services and scopes, and
           system.slice with its direct children
  top      the TOP_TREES largest process trees by summed RSS. A tree is the
           processes sharing a session and cgroup; its root is the member
           whose parent is outside it. Fields: pid, comm, cmd, cg, start
           (Unix time), rss, n (process count), big ([pid, comm, rss] of the
           largest member when that is not the root)
  late     milliseconds this sample started after its scheduled time because
           the previous one overran the interval; absent when on time

The process never forks and holds little memory, so it keeps sampling under
pressure. A failed sample is reported on stderr and the loop continues; an
unreadable cgroup or process is left out of its sample.
"""

import gzip
import json
import os
import shutil
import sys
import time
from pathlib import Path

INTERVAL = 10
RETAIN_DAYS = 14
COMPACT_EVERY = 360  # samples, one hour
TOP_TREES = 5
CMDLINE_CHARS = 200
MIB = 1024 * 1024
PAGE = os.sysconf("SC_PAGE_SIZE")
CGROUP_ROOT = Path("/sys/fs/cgroup")
PROC_ROOT = Path("/proc")
UNIT_SUFFIXES = (".slice", ".service", ".scope")


def read(path):
    try:
        return path.read_text(errors="replace")
    except OSError:
        return None


def keyed(text):
    """Parse "key value" lines (meminfo, vmstat, memory.stat) into ints."""
    result = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            result[parts[0].rstrip(":")] = int(parts[1])
    return result


def pressure(text):
    """Return [some, full] avg10 from a PSI file."""
    values = {}
    for line in (text or "").splitlines():
        kind, *fields = line.split() or [""]
        averages = dict(f.split("=", 1) for f in fields if "=" in f)
        if "avg10" in averages:
            values[kind] = float(averages["avg10"])
    return [values.get("some"), values.get("full")]


def mib(value):
    return None if value is None else round(value / MIB)


def cgroup_sample(path):
    current = read(path / "memory.current")
    if current is None:
        return None
    stat = keyed(read(path / "memory.stat"))
    return [
        mib(int(current)),
        *(mib(stat.get(key)) for key in ("anon", "file", "shmem")),
        *pressure(read(path / "memory.pressure")),
    ]


def unit_cgroups(path, name):
    """Yield (name, path) for a cgroup and its nested slices, services and scopes."""
    yield name, path
    if not path.name.endswith(".slice") and name != "~":
        return
    try:
        children = sorted(p for p in path.iterdir() if p.is_dir() and p.name.endswith(UNIT_SUFFIXES))
    except OSError:
        return
    for child in children:
        yield from unit_cgroups(child, f"{name}/{child.name}")


def cgroups(uid):
    user = CGROUP_ROOT / f"user.slice/user-{uid}.slice/user@{uid}.service"
    system = CGROUP_ROOT / "system.slice"
    found = list(unit_cgroups(user, "~"))
    found.append(("system.slice", system))
    try:
        found += sorted(
            (f"system.slice/{p.name}", p) for p in system.iterdir() if p.is_dir() and p.name.endswith(UNIT_SUFFIXES)
        )
    except OSError:
        pass
    result = {}
    for name, path in found:
        try:
            sample = cgroup_sample(path)
        except ValueError as error:  # Unparsable contents; drop this cgroup, not the sample.
            print(f"memory-recorder: skipped cgroup {name}: {error}", file=sys.stderr, flush=True)
            continue
        if sample is not None:
            result[name] = sample
    return result


def cgroup_name(text, uid):
    path = (text or "").strip().partition("::")[2]
    user = f"/user.slice/user-{uid}.slice/user@{uid}.service"
    if path == user or path.startswith(user + "/"):
        return "~" + path[len(user):]
    return path.lstrip("/")


def processes(uid):
    """Yield one dict per user-space process; vanished processes are skipped."""
    for entry in PROC_ROOT.iterdir():
        if not entry.name.isdigit():
            continue
        stat, statm, cgroup = read(entry / "stat"), read(entry / "statm"), read(entry / "cgroup")
        if not (stat and statm and cgroup):
            continue
        try:
            comm = stat[stat.index("(") + 1:stat.rindex(")")]
            fields = stat[stat.rindex(")") + 2:].split()
            process = {
                "pid": int(entry.name),
                "ppid": int(fields[1]),
                "sid": int(fields[3]),
                "start_ticks": int(fields[19]),
                "comm": comm,
                "cg": cgroup_name(cgroup, uid),
                "rss": int(statm.split()[1]) * PAGE,
            }
        except (ValueError, IndexError):
            continue
        if process["rss"]:
            yield process


def top_trees(uid, boot_time):
    trees = {}
    for process in processes(uid):
        trees.setdefault((process["sid"], process["cg"]), []).append(process)
    ranked = sorted(trees.values(), key=lambda members: -sum(p["rss"] for p in members))
    ticks = os.sysconf("SC_CLK_TCK")
    result = []
    for members in ranked[:TOP_TREES]:
        pids = {p["pid"] for p in members}
        root = min(
            (p for p in members if p["ppid"] not in pids),
            key=lambda p: p["start_ticks"],
            default=members[0],
        )
        biggest = max(members, key=lambda p: p["rss"])
        cmdline = (read(PROC_ROOT / str(root["pid"]) / "cmdline") or "").replace("\0", " ").strip()
        tree = {
            "pid": root["pid"],
            "comm": root["comm"],
            "cmd": cmdline[:CMDLINE_CHARS],
            "cg": root["cg"],
            "start": round(boot_time + root["start_ticks"] / ticks),
            "rss": mib(sum(p["rss"] for p in members)),
            "n": len(members),
        }
        if biggest is not root:
            tree["big"] = [biggest["pid"], biggest["comm"], mib(biggest["rss"])]
        result.append(tree)
    return result


def sample(uid, boot, boot_time):
    meminfo = keyed(read(PROC_ROOT / "meminfo"))
    vmstat = keyed(read(PROC_ROOT / "vmstat"))
    balloon = vmstat.get("balloon_inflate", 0) - vmstat.get("balloon_deflate", 0)
    return {
        "v": 1,
        "t": round(time.time(), 1),
        "boot": boot,
        "mem": {
            "avail": mib(meminfo.get("MemAvailable", 0) * 1024),
            "anon": mib(meminfo.get("AnonPages", 0) * 1024),
            "balloon": mib(balloon * PAGE),
        },
        "psi": pressure(read(PROC_ROOT / "pressure/memory")),
        "cg": cgroups(uid),
        "top": top_trees(uid, boot_time),
    }


def day_file(directory, timestamp):
    return directory / time.strftime("%Y-%m-%d.jsonl", time.localtime(timestamp))


def write(directory, record):
    line = json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n"
    with open(day_file(directory, record["t"]), "a", encoding="utf-8") as stream:
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())


def compact(directory, now):
    """Gzip finished days and delete days older than RETAIN_DAYS."""
    today = day_file(directory, now)
    for path in sorted(directory.glob("*.jsonl")):
        if path == today:
            continue
        target = path.with_name(path.name + ".gz")
        partial = path.with_name(path.name + ".gz.partial")
        with open(path, "rb") as source, gzip.open(partial, "wb") as sink:
            shutil.copyfileobj(source, sink)
        if target.exists():  # The clock moved back into a finished day; gzip members concatenate.
            with open(partial, "rb") as source, open(target, "ab") as sink:
                shutil.copyfileobj(source, sink)
            partial.unlink()
        else:
            partial.rename(target)
        path.unlink()
    for path in directory.glob("*.jsonl.gz"):
        if now - path.stat().st_mtime > RETAIN_DAYS * 86400:
            path.unlink()


def run(directory, uid, boot, boot_time, clock=time.monotonic, sleep=time.sleep):
    """Sample every INTERVAL seconds forever."""
    samples = 0
    late = 0
    deadline = clock()
    while True:
        try:
            record = sample(uid, boot, boot_time)
            if late:
                record["late"] = late
            write(directory, record)
            if samples % COMPACT_EVERY == 0:
                compact(directory, time.time())
        except Exception as error:  # Keep sampling; one bad read must not stop the record.
            print(f"memory-recorder: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        samples += 1
        deadline += INTERVAL
        now = clock()  # Read once: a second read could land past the deadline.
        # A scan that overran (heavy pressure, suspend) starts the next one now
        # and restarts the cadence there instead of catching up.
        late = max(0, round((now - deadline) * 1000))
        deadline = max(deadline, now)
        sleep(deadline - now)


def main(argv):
    default = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "memory-recorder"
    directory = Path(argv[1]) if len(argv) > 1 else default
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)  # It records command lines.
    boot = (read(PROC_ROOT / "sys/kernel/random/boot_id") or "").strip().replace("-", "")[:8]
    boot_time = keyed(read(PROC_ROOT / "stat")).get("btime", 0)
    run(directory, os.getuid(), boot, boot_time)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
