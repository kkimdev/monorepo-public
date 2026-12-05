"""Check the memory recorder against a fake /proc and cgroup tree."""

import contextlib
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest


RECORDER_FILE = Path(__file__).resolve().parents[1] / "memory-recorder.py"
SPEC = importlib.util.spec_from_file_location("memory_recorder", RECORDER_FILE)
RECORDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RECORDER)

UID = 1000
USER = f"user.slice/user-{UID}.slice/user@{UID}.service"
MIB = 1024 * 1024
PAGE = RECORDER.PAGE
TICKS = os.sysconf("SC_CLK_TCK")
BOOT_TIME = 1_700_000_000
PSI = "some avg10={} avg60=0.00 avg300=0.00 total=1\nfull avg10={} avg60=0.00 avg300=0.00 total=1\n"


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proc = self.root / "proc"
        self.cgroup = self.root / "cgroup"
        self.patch("PROC_ROOT", self.proc)
        self.patch("CGROUP_ROOT", self.cgroup)
        self.write(self.proc / "meminfo", "MemTotal: 4000 kB\nMemAvailable: 2048 kB\nAnonPages: 1024 kB\n")
        balloon_pages = 3 * MIB // PAGE
        self.write(self.proc / "vmstat", f"nr_free_pages 1\nballoon_inflate {balloon_pages + 5}\nballoon_deflate 5\n")
        self.write(self.proc / "pressure/memory", PSI.format("1.50", "0.25"))

    def tearDown(self):
        self.tmp.cleanup()

    def patch(self, name, value):
        original = getattr(RECORDER, name)
        setattr(RECORDER, name, value)
        self.addCleanup(setattr, RECORDER, name, original)

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def add_cgroup(self, name, current_mib, some="0.00"):
        path = self.cgroup / name
        self.write(path / "memory.current", f"{current_mib * MIB}\n")
        self.write(path / "memory.stat", f"anon {MIB}\nfile {2 * MIB}\nshmem 0\n")
        self.write(path / "memory.pressure", PSI.format(some, "0.00"))

    def add_process(self, pid, ppid, sid, comm, rss_mib, cgroup, cmdline=b"", start_ticks=0):
        path = self.proc / str(pid)
        fields = ["S", ppid, sid, sid, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, start_ticks]
        self.write(path / "stat", f"{pid} ({comm}) " + " ".join(map(str, fields)) + " 0 0\n")
        self.write(path / "statm", f"0 {rss_mib * MIB // PAGE} 0 0 0 0 0\n")
        self.write(path / "cgroup", f"0::/{cgroup}\n")
        (path / "cmdline").write_bytes(cmdline)

    def test_cgroups_stop_at_units_and_include_system_services(self):
        self.add_cgroup(USER, 100)
        self.add_cgroup(f"{USER}/app.slice", 90, some="4.00")
        self.add_cgroup(f"{USER}/app.slice/app-orca\\x2dide-1.scope", 80)
        self.add_cgroup(f"{USER}/app.slice/app-orca\\x2dide-1.scope/sub", 1)
        self.add_cgroup(f"{USER}/openkache.slice/openkache-build.slice/build.service", 5)
        self.add_cgroup("system.slice", 50)
        self.add_cgroup("system.slice/nix-daemon.service", 40)
        record = RECORDER.sample(UID, "abcd1234", BOOT_TIME)
        self.assertEqual(sorted(record["cg"]), [
            "system.slice",
            "system.slice/nix-daemon.service",
            "~",
            "~/app.slice",
            "~/app.slice/app-orca\\x2dide-1.scope",
            "~/openkache.slice/openkache-build.slice/build.service",
        ])
        self.assertEqual(record["cg"]["~/app.slice"], [90, 1, 2, 0, 4.0, 0.0])
        self.assertEqual(record["mem"], {"avail": 2, "anon": 1, "balloon": 3})
        self.assertEqual(record["psi"], [1.5, 0.25])
        self.assertEqual(record["boot"], "abcd1234")

    def test_process_trees_group_by_session_and_cgroup(self):
        orca = f"{USER}/app.slice/app-orca\\x2dide-1.scope"
        self.add_process(10, 1, 10, "orca-ide", 60, orca, b"orca-ide\0--flag", start_ticks=TICKS * 7)
        self.add_process(11, 10, 10, "orca-ide", 50, orca)
        # An agent in its own session under Orca, with a large child.
        self.add_process(20, 10, 20, ".claude-wrapped", 30, orca, b"claude\0" + b"x" * 400)
        self.add_process(21, 20, 20, "nix", 200, orca)
        # Same session, different cgroup: a separate tree.
        self.add_process(22, 20, 20, "qemu (vm) x", 70, f"{USER}/background.slice/lab.scope")
        self.add_process(30, 1, 30, "rustc", 5, "system.slice/nix-daemon.service")
        self.add_process(2, 0, 0, "kthreadd", 0, "")
        trees = RECORDER.sample(UID, "x", BOOT_TIME)["top"]
        self.assertEqual([(t["pid"], t["rss"], t["n"]) for t in trees], [(20, 230, 2), (10, 110, 2), (22, 70, 1), (30, 5, 1)])
        agent, orca_tree, vm = trees[:3]
        self.assertEqual(agent["big"], [21, "nix", 200])
        self.assertEqual(len(agent["cmd"]), RECORDER.CMDLINE_CHARS)
        self.assertEqual(orca_tree["cmd"], "orca-ide --flag")
        self.assertEqual(orca_tree["start"], BOOT_TIME + 7)
        self.assertEqual(orca_tree["cg"], "~/app.slice/app-orca\\x2dide-1.scope")
        self.assertNotIn("big", orca_tree)
        self.assertEqual(vm["comm"], "qemu (vm) x")

    def test_missing_files_do_not_fail_a_sample(self):
        (self.proc / "meminfo").unlink()
        self.add_process(40, 1, 40, "gone", 1, "system.slice/x.service")
        (self.proc / "40" / "statm").unlink()
        record = RECORDER.sample(UID, "x", BOOT_TIME)
        self.assertEqual(record["cg"], {})
        self.assertEqual(record["top"], [])
        self.assertEqual(record["mem"]["avail"], 0)

    def test_unparsable_cgroup_is_left_out(self):
        self.add_cgroup("system.slice", 50)
        self.add_cgroup("system.slice/bad.service", 1)
        self.write(self.cgroup / "system.slice/bad.service/memory.current", "garbage\n")
        self.add_cgroup("system.slice/bad-psi.service", 1)
        self.write(self.cgroup / "system.slice/bad-psi.service/memory.pressure", "some avg10=x\n")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            record = RECORDER.sample(UID, "x", BOOT_TIME)
        self.assertEqual(sorted(record["cg"]), ["system.slice"])
        # Reported, so a parsing bug is not silent: "...: skipped cgroup <name>: <error>".
        self.assertRegex(stderr.getvalue(), (
            r"\Amemory-recorder: skipped cgroup system\.slice/bad-psi\.service: .+\n"
            r"memory-recorder: skipped cgroup system\.slice/bad\.service: .+\n\Z"
        ))

    def test_overrun_samples_now_and_records_how_late(self):
        """A scan longer than the interval used to crash on a negative sleep."""
        out = self.root / "out"
        out.mkdir()
        clock = [100.0]
        scans = iter([1, 15, 1, 25, 1])  # seconds each sample takes
        sleeps = []
        real_sample = RECORDER.sample

        def slow_sample(*args):
            clock[0] += next(scans)
            return real_sample(*args)

        class Stop(Exception):
            pass

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 5:
                raise Stop
            clock[0] += seconds

        self.patch("sample", slow_sample)
        with self.assertRaises(Stop):
            RECORDER.run(out, UID, "x", BOOT_TIME, clock=lambda: clock[0], sleep=sleep)
        # Overruns sleep 0 and restart the cadence from then, without catching up.
        self.assertEqual(sleeps, [9, 0, 9, 0, 9])
        records = [json.loads(line) for path in out.iterdir() for line in path.read_text().splitlines()]
        self.assertEqual([r.get("late") for r in records], [None, None, 5000, None, 15000])

    def test_write_appends_json_lines_and_compact_gzips_finished_days(self):
        out = self.root / "out"
        out.mkdir()
        now = time.time()
        yesterday = now - 86400
        for t in (yesterday, yesterday + 1, now):
            RECORDER.write(out, {"t": t})
        old = out / "2000-01-01.jsonl.gz"
        old.write_bytes(gzip.compress(b"{}\n"))
        os.utime(old, (0, 0))
        RECORDER.compact(out, now)
        finished = RECORDER.day_file(out, yesterday)
        self.assertEqual(sorted(p.name for p in out.iterdir()), sorted([
            RECORDER.day_file(out, now).name,
            finished.name + ".gz",
        ]))
        lines = gzip.decompress((out / (finished.name + ".gz")).read_bytes()).decode().splitlines()
        self.assertEqual([json.loads(line)["t"] for line in lines], [yesterday, yesterday + 1])
        # A day that reappears (clock moved back) is appended as another gzip member.
        RECORDER.write(out, {"t": yesterday + 2})
        RECORDER.compact(out, now)
        lines = gzip.decompress((out / (finished.name + ".gz")).read_bytes()).decode().splitlines()
        self.assertEqual(len(lines), 3)


if __name__ == "__main__":
    unittest.main()
