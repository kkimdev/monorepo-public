"""Test which files `cros clean` compresses again and which it lets share blocks.

The choices are tested with fake file maps; the tests that change real files
run only where the home folder is on btrfs.

Run with: python3 -m unittest discover -s chromeos-dev-setup/tests -v
"""

import contextlib
import importlib.util
import io
import itertools
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "cros" / "reclaim.py"
SPEC = importlib.util.spec_from_file_location("reclaim", SCRIPT)
reclaim = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reclaim)

KIB = 1 << 10
TEXT = b"the same words again and again\n"


def text(size):
    return (TEXT * (size // len(TEXT) + 1))[:size]


class Choice(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="cros reclaim test ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def pieces(self, data, extents, can_compress=True):
        path = self.root / "file"
        path.write_bytes(data)
        with mock.patch.object(reclaim, "extents", lambda descriptor: iter(extents)), \
                mock.patch.object(reclaim, "can_compress", return_value=can_compress):
            return list(reclaim.pieces(path))

    def test_uncompressed_text_is_chosen(self):
        size = 256 * KIB
        self.assertEqual(self.pieces(text(size), [(0, size, 0)]), [(0, size)])

    def test_compressed_text_is_left(self):
        size = 256 * KIB
        self.assertEqual(self.pieces(text(size), [(0, size, reclaim.ENCODED)]), [])

    def test_a_file_btrfs_never_compresses_is_left(self):
        size = 256 * KIB
        self.assertEqual(self.pieces(text(size), [(0, size, 0)], can_compress=False), [])

    def test_data_that_does_not_shrink_is_left(self):
        size = 256 * KIB
        self.assertEqual(self.pieces(os.urandom(size), [(0, size, 0)]), [])

    def test_a_small_uncompressed_tail_of_a_large_file_is_left(self):
        size, tail = 2048 * KIB, 100 * KIB
        self.assertEqual(self.pieces(text(size), [
            (0, size - tail, reclaim.ENCODED), (size - tail, tail, 0)]), [])

    def test_data_shared_with_other_files_is_left(self):
        size = 256 * KIB
        self.assertEqual(self.pieces(text(size), [(0, size, reclaim.SHARED)]), [])

    def test_only_the_grown_piece_of_a_large_file_is_chosen(self):
        with mock.patch.object(reclaim, "PIECE", 256 * KIB):
            self.assertEqual(self.pieces(text(600 * KIB), [
                (0, 256 * KIB, reclaim.ENCODED), (256 * KIB, 344 * KIB, 0)]),
                [(256 * KIB, 256 * KIB), (512 * KIB, 88 * KIB)])

    def test_files_skips_links_small_files_and_second_names(self):
        (self.root / "folder").mkdir()
        big = self.root / "folder" / "big"
        big.write_bytes(text(100 * KIB))
        os.link(big, self.root / "folder" / "again")
        (self.root / "link").symlink_to(big)
        (self.root / "small").write_bytes(b"x")
        os.mkfifo(self.root / "pipe")
        found = [size for _, size in reclaim.files(self.root)]
        self.assertEqual(found, [100 * KIB])

    def test_progress_is_one_line_on_a_terminal_and_nothing_elsewhere(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        for stream, lines in ((Terminal(), 1), (io.StringIO(), 0)):
            progress = reclaim.Progress(stream)
            progress.show("x" * 500, now=True)
            progress.show("too soon after the last")
            self.assertEqual(stream.getvalue().count("cros: "), lines)
            self.assertNotIn("\n", stream.getvalue())
            self.assertNotIn("too soon", stream.getvalue())
            self.assertLess(len(stream.getvalue()), 500)

    def test_time_left(self):
        for elapsed, expected in ((1, "under a minute left"), (600, "about 30 min left"),
                                  (3600, "about 3.0 h left")):
            self.assertEqual(reclaim.time_left(1, 4, elapsed), expected)

    def test_files_survives_folders_that_go_away_and_stays_on_its_device(self):
        (self.root / "file").write_bytes(text(100 * KIB))
        (self.root / "gone").mkdir()
        real = os.scandir

        def scandir(path):
            if str(path).endswith("gone"):
                raise FileNotFoundError(path)
            return real(path)

        with mock.patch.object(os, "scandir", scandir):
            self.assertEqual([size for _, size in reclaim.files(self.root)], [100 * KIB])
        self.assertFalse(any(path.startswith(("/proc/", "/dev/", "/sys/"))
                             for path, _ in itertools.islice(reclaim.files(Path("/")), 2000)))

    def test_main_leaves_other_file_systems(self):
        with mock.patch.object(reclaim, "is_btrfs", return_value=False), \
                mock.patch.object(reclaim, "work_off") as work, \
                mock.patch.object(os, "nice"), mock.patch.object(os, "sched_setscheduler"):
            reclaim.main(self.root)
        work.assert_not_called()

    def test_equal_files_are_grouped_by_contents_and_place(self):
        samples = {"a": (b"one", 1), "b": (b"one", 2), "shares a": (b"one", 1),
                   "c": (b"two", 3), "unreadable": None}
        found = [(name, 100) for name in samples] + [("alone", 7)]
        with mock.patch.object(reclaim, "files", return_value=iter(found)), \
                mock.patch.object(reclaim, "sample", side_effect=lambda path, _: samples[path]):
            steps = list(reclaim.sharing_steps(self.root, reclaim.Progress(io.StringIO())))
        self.assertEqual(steps, [([2], ["a", "b"], 100)])


GIB = 1 << 30
DEVICE = 512 * GIB
START = "-dusage={},limit=" + str(reclaim.CHUNKS_PER_STEP)


class FakeBtrfs:
    """Stands in for btrfs on one device: its unallocated space and a scripted balance.

    Each balance start takes the next step: ("done", relocated, free_after),
    ("error", output, state_after) or ("interrupt", state_after), which raises
    KeyboardInterrupt as Ctrl-C does during a call.
    """

    def __init__(self, free, steps=(), state="none", size=DEVICE):
        self.size, self.free, self.state = size, free, state
        self.steps = list(steps)
        self.calls = []

    def starts(self):
        return [call[2] for call in self.calls if call[:2] == ["balance", "start"]]

    def __call__(self, *arguments):
        self.calls.append(list(arguments))
        if arguments[:2] == ("filesystem", "usage"):
            return 0, (f"Overall:\n    Device size:\t\t {self.size}\n"
                       f"    Device unallocated:\t\t {self.free}\n")
        if arguments[:2] == ("balance", "status"):
            if self.state == "none":
                return 0, "No balance found on '/'\n"
            return 0, f"Balance on '/' is {self.state}\n"
        if arguments[:2] == ("balance", "cancel"):
            self.state = "none"
            return 0, "Balance cancelled\n"
        if not self.steps:
            raise AssertionError("more balance steps than the test expects")
        kind, *rest = self.steps.pop(0)
        if kind == "done":
            relocated, self.free = rest
            return 0, ("Dumping filters: flags 0x1, state 0x0, force is off\n"
                       f"Done, had to relocate {relocated} out of 9 chunks\n")
        if kind == "error":
            output, self.state = rest
            return 1, output
        self.state = rest[0]
        raise KeyboardInterrupt


class Balance(unittest.TestCase):
    def run_rebalance(self, device):
        """Runs rebalance against the fake; returns (its messages, the sleeps between steps)."""
        messages = io.StringIO()
        with mock.patch.object(reclaim, "btrfs", device), \
                mock.patch.object(reclaim.time, "sleep") as sleep, \
                contextlib.redirect_stderr(messages):
            reclaim.rebalance(Path("/"), reclaim.Progress(io.StringIO()))
        return messages.getvalue(), sleep

    def test_the_machine_with_two_percent_unallocated_is_balanced(self):
        # 10 GiB of 512 GiB is 2%: one level moves chunks, then each level finds none.
        device = FakeBtrfs(10 * GIB, [("done", 5, 30 * GIB), ("done", 0, 30 * GIB),
                                      ("done", 0, 30 * GIB), ("done", 0, 30 * GIB),
                                      ("done", 0, 30 * GIB)])
        messages, _ = self.run_rebalance(device)
        self.assertEqual(device.starts(), [START.format(usage) for usage in (0, 0, 10, 20, 30)])
        self.assertEqual(device.steps, [])
        self.assertIn("balancing data chunks, 2.0% of the device", messages)
        self.assertIn("(no more to gain from data chunks up to 30% full)", messages)

    def test_a_device_with_enough_unallocated_is_left_alone(self):
        # Just above the low share, and the goal: neither starts a balance.
        for free in (DEVICE // 20 + GIB, DEVICE // 10):
            with self.subTest(free=free):
                device = FakeBtrfs(free)
                messages, _ = self.run_rebalance(device)
                self.assertEqual(device.starts(), [])
                self.assertIn("balancing not needed", messages)

    def test_a_balance_already_running_or_paused_is_left_alone(self):
        # Reported even when the unallocated space would not need a balance.
        for state, free in (("running", GIB), ("paused", GIB), ("paused", DEVICE // 10)):
            with self.subTest(state=state, free=free):
                device = FakeBtrfs(free, state=state)
                messages, _ = self.run_rebalance(device)
                self.assertEqual(device.starts(), [])
                self.assertEqual(device.state, state)
                self.assertIn(f"a balance is {state}; leaving it alone", messages)

    def test_stops_once_the_goal_is_unallocated(self):
        device = FakeBtrfs(2 * GIB, [("done", 5, 30 * GIB)], size=100 * GIB)
        messages, _ = self.run_rebalance(device)
        self.assertEqual(device.starts(), [START.format(0)])
        self.assertIn("(reached the goal)", messages)

    def test_ends_when_no_chunk_is_emptier_than_the_last_level(self):
        device = FakeBtrfs(10 * GIB, [("done", 0, 10 * GIB)] * len(reclaim.USAGE_LEVELS))
        messages, _ = self.run_rebalance(device)
        self.assertEqual(device.starts(), [START.format(usage) for usage in reclaim.USAGE_LEVELS])
        self.assertIn("(no more to gain from data chunks up to 30% full)", messages)
        self.assertEqual(device.steps, [])

    def test_levels_rise_only_after_a_level_has_nothing_left(self):
        device = FakeBtrfs(10 * GIB, [("done", 5, 20 * GIB), ("done", 0, 20 * GIB),
                                      ("done", 5, 25 * GIB), ("done", 0, 25 * GIB),
                                      ("done", 0, 25 * GIB), ("done", 0, 25 * GIB)])
        self.run_rebalance(device)
        self.assertEqual(device.starts(), [START.format(usage) for usage in (0, 0, 10, 10, 20, 30)])

    def test_a_step_that_gains_no_space_moves_on_to_the_next_level(self):
        device = FakeBtrfs(10 * GIB, [("done", 3, 10 * GIB), ("done", 3, 9 * GIB),
                                      ("done", 5, 60 * GIB)])
        messages, _ = self.run_rebalance(device)
        self.assertEqual(device.starts(), [START.format(usage) for usage in (0, 10, 20)])
        self.assertIn("(reached the goal)", messages)

    def test_each_step_is_followed_by_a_rest(self):
        device = FakeBtrfs(10 * GIB, [("done", 5, 20 * GIB)] + [("done", 0, 20 * GIB)] * 4)
        _, sleep = self.run_rebalance(device)
        self.assertEqual(sleep.call_count, 5)

    def test_an_error_is_raised_and_nothing_is_cancelled(self):
        device = FakeBtrfs(10 * GIB, [("error", "ERROR: error during balancing '/': "
                                       "No space left on device\n", "none")])
        with self.assertRaises(reclaim.BalanceError) as raised:
            self.run_rebalance(device)
        self.assertIn("No space left on device", str(raised.exception))
        self.assertNotIn(["balance", "cancel", "/"], device.calls)

    def test_a_balance_another_session_starts_is_left_alone(self):
        device = FakeBtrfs(10 * GIB, [("error", "ERROR: balance already running\n", "running")])
        messages, _ = self.run_rebalance(device)
        self.assertEqual(device.state, "running")
        self.assertNotIn(["balance", "cancel", "/"], device.calls)
        self.assertIn("(another balance is running or paused)", messages)

    def test_an_interrupted_balance_is_cancelled_not_left_paused(self):
        device = FakeBtrfs(10 * GIB, [("interrupt", "paused")])
        with self.assertRaises(KeyboardInterrupt):
            self.run_rebalance(device)
        self.assertEqual(device.state, "none")
        self.assertIn(["balance", "cancel", "/"], device.calls)

    def test_main_balances_last_after_compression_and_sharing(self):
        order = []

        def record_work(verb, *_):
            order.append(verb)
            return 0

        with mock.patch.object(reclaim, "is_btrfs", return_value=True), \
                mock.patch.object(reclaim, "compression_steps", return_value=iter([])), \
                mock.patch.object(reclaim, "sharing_steps", return_value=iter([])), \
                mock.patch.object(reclaim, "work_off", side_effect=record_work), \
                mock.patch.object(reclaim, "rebalance", side_effect=lambda *_: order.append("balance")), \
                mock.patch.object(os, "nice"), mock.patch.object(os, "sched_setscheduler"), \
                contextlib.redirect_stderr(io.StringIO()):
            reclaim.main(Path("/"))
        self.assertEqual(order, ["compressing", "sharing", "balance"])

    def test_the_constants_are_shares_in_order(self):
        self.assertLess(reclaim.LOW_UNALLOCATED, reclaim.GOAL_UNALLOCATED)
        self.assertLess(reclaim.GOAL_UNALLOCATED, 1)
        self.assertEqual(reclaim.USAGE_LEVELS, tuple(sorted(set(reclaim.USAGE_LEVELS))))
        self.assertEqual(reclaim.USAGE_LEVELS[-1], 30)


@unittest.skipUnless(shutil.which("btrfs") and reclaim.is_btrfs(Path.home()),
                     "needs btrfs-progs and a home folder on btrfs")
class RealFile(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix=".cros-reclaim-test-", dir=Path.home())
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def work_off(self, steps, act):
        progress = reclaim.Progress(io.StringIO())
        with mock.patch.object(reclaim, "stored", return_value=None):
            reclaim.work_off("testing", list(steps(self.root, progress)), act, progress, rest=0)

    def place(self, path):
        subprocess.run(["sync", "-f", path], check=True)
        return reclaim.sample(path, path.stat().st_size)[1]

    def test_equal_files_share_until_one_is_written(self):
        # Random data, so that nothing is compressed or equal by chance.
        data = os.urandom(300 * KIB + 5)
        almost = data[:200 * KIB] + b"!" + data[200 * KIB + 1:]
        for name, contents in (("one", data), ("two", data), ("almost", almost)):
            (self.root / name).write_bytes(contents)
        two = self.root / "two"
        two.chmod(0o444)
        before = two.stat()
        self.assertNotEqual(self.place(self.root / "one"), self.place(two))

        # Even files the samples cannot tell apart are compared by the kernel.
        with mock.patch.object(reclaim.hashlib, "blake2b", lambda: mock.Mock(
                digest=lambda: b"the same", update=lambda data: None)):
            self.work_off(reclaim.sharing_steps, reclaim.share)

        self.assertEqual(self.place(self.root / "one"), self.place(two))
        after = two.stat()
        self.assertEqual((after.st_mtime_ns, after.st_mode, after.st_ino),
                         (before.st_mtime_ns, before.st_mode, before.st_ino))
        self.assertEqual((self.root / "almost").read_bytes(), almost)
        with (self.root / "one").open("r+b") as file:
            file.write(b"changed")
        self.assertEqual((self.root / "one").read_bytes(), b"changed" + data[7:])
        self.assertEqual(two.read_bytes(), data)

    def test_a_file_grown_by_small_writes_is_compressed_and_unchanged(self):
        path, data = self.root / "log", text(256 * KIB)
        with path.open("wb", buffering=0) as log:
            for start in range(0, len(data), 4 * KIB):
                log.write(data[start:start + 4 * KIB])
                os.fsync(log.fileno())
        self.assertEqual(list(reclaim.pieces(path)), [(0, len(data))])
        never = self.root / "never"
        never.touch()
        subprocess.run(["chattr", "+C", never], check=True)
        never.write_bytes(data)
        os.sync()
        self.assertEqual(list(reclaim.pieces(never)), [])
        self.work_off(reclaim.compression_steps, reclaim.compress)
        subprocess.run(["sync", "-f", path], check=True)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(list(reclaim.pieces(path)), [])


if __name__ == "__main__":
    unittest.main()
