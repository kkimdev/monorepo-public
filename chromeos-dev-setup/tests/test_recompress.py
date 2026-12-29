"""Test which parts of files `cros clean` compresses again.

The choice is tested with a fake extent map; one test writes and compresses a
real file and runs only where the home folder is on btrfs.

Run with: python3 -m unittest discover -s chromeos-dev-setup/tests -v
"""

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


SCRIPT = Path(__file__).resolve().parents[1] / "cros" / "recompress.py"
SPEC = importlib.util.spec_from_file_location("recompress", SCRIPT)
recompress = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recompress)

KIB = 1 << 10
TEXT = b"the same words again and again\n"


def text(size):
    return (TEXT * (size // len(TEXT) + 1))[:size]


class Choice(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="cros recompress test ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def pieces(self, data, extents, can_compress=True):
        path = self.root / "file"
        path.write_bytes(data)
        with mock.patch.object(recompress, "extents", lambda descriptor: iter(extents)), \
                mock.patch.object(recompress, "can_compress", return_value=can_compress):
            return list(recompress.pieces(path))

    def test_uncompressed_text_is_chosen(self):
        size = 256 * KIB
        self.assertEqual(self.pieces(text(size), [(0, size, 0)]), [(0, size)])

    def test_compressed_text_is_left(self):
        size = 256 * KIB
        self.assertEqual(self.pieces(text(size), [(0, size, recompress.ENCODED)]), [])

    def test_a_file_btrfs_never_compresses_is_left(self):
        size = 256 * KIB
        self.assertEqual(self.pieces(text(size), [(0, size, 0)], can_compress=False), [])

    def test_data_that_does_not_shrink_is_left(self):
        size = 256 * KIB
        self.assertEqual(self.pieces(os.urandom(size), [(0, size, 0)]), [])

    def test_a_small_uncompressed_tail_of_a_large_file_is_left(self):
        size, tail = 2048 * KIB, 100 * KIB
        self.assertEqual(self.pieces(text(size), [
            (0, size - tail, recompress.ENCODED), (size - tail, tail, 0)]), [])

    def test_data_shared_with_other_files_is_left(self):
        size = 256 * KIB
        self.assertEqual(self.pieces(text(size), [(0, size, recompress.SHARED)]), [])

    def test_only_the_grown_piece_of_a_large_file_is_chosen(self):
        with mock.patch.object(recompress, "PIECE", 256 * KIB):
            self.assertEqual(self.pieces(text(600 * KIB), [
                (0, 256 * KIB, recompress.ENCODED), (256 * KIB, 344 * KIB, 0)]),
                [(256 * KIB, 256 * KIB), (512 * KIB, 88 * KIB)])

    def test_files_skips_links_small_files_and_second_names(self):
        (self.root / "folder").mkdir()
        big = self.root / "folder" / "big"
        big.write_bytes(text(100 * KIB))
        os.link(big, self.root / "folder" / "again")
        (self.root / "link").symlink_to(big)
        (self.root / "small").write_bytes(b"x")
        os.mkfifo(self.root / "pipe")
        found = [size for _, size in recompress.files(self.root)]
        self.assertEqual(found, [100 * KIB])

    def test_progress_is_one_line_on_a_terminal_and_nothing_elsewhere(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        for stream, lines in ((Terminal(), 1), (io.StringIO(), 0)):
            progress = recompress.Progress(stream)
            progress.show("x" * 500, now=True)
            progress.show("too soon after the last")
            self.assertEqual(stream.getvalue().count("cros: "), lines)
            self.assertNotIn("\n", stream.getvalue())
            self.assertNotIn("too soon", stream.getvalue())
            self.assertLess(len(stream.getvalue()), 500)

    def test_time_left(self):
        for elapsed, expected in ((1, "under a minute left"), (600, "about 30 min left"),
                                  (3600, "about 3.0 h left")):
            self.assertEqual(recompress.time_left(1, 4, elapsed), expected)

    def test_files_survives_folders_that_go_away_and_stays_on_its_device(self):
        (self.root / "file").write_bytes(text(100 * KIB))
        (self.root / "gone").mkdir()
        real = os.scandir

        def scandir(path):
            if str(path).endswith("gone"):
                raise FileNotFoundError(path)
            return real(path)

        with mock.patch.object(os, "scandir", scandir):
            self.assertEqual([size for _, size in recompress.files(self.root)], [100 * KIB])
        self.assertFalse(any(path.startswith(("/proc/", "/dev/", "/sys/"))
                             for path, _ in itertools.islice(recompress.files(Path("/")), 2000)))

    def test_main_leaves_other_file_systems(self):
        with mock.patch.object(recompress, "is_btrfs", return_value=False), \
                mock.patch.object(recompress, "recompress") as work, \
                mock.patch.object(os, "nice"), mock.patch.object(os, "sched_setscheduler"):
            recompress.main(self.root)
        work.assert_not_called()


@unittest.skipUnless(shutil.which("btrfs") and recompress.is_btrfs(Path.home()),
                     "needs btrfs-progs and a home folder on btrfs")
class RealFile(unittest.TestCase):
    def test_a_file_grown_by_small_writes_is_compressed_and_unchanged(self):
        folder = tempfile.TemporaryDirectory(prefix=".cros-recompress-test-", dir=Path.home())
        self.addCleanup(folder.cleanup)
        path, data = Path(folder.name) / "log", text(256 * KIB)
        with path.open("wb", buffering=0) as log:
            for start in range(0, len(data), 4 * KIB):
                log.write(data[start:start + 4 * KIB])
                os.fsync(log.fileno())
        self.assertEqual(list(recompress.pieces(path)), [(0, len(data))])
        never = Path(folder.name) / "never"
        never.touch()
        subprocess.run(["chattr", "+C", never], check=True)
        never.write_bytes(data)
        os.sync()
        self.assertEqual(list(recompress.pieces(never)), [])
        with mock.patch.object(recompress, "stored", return_value=None):
            recompress.recompress(Path(folder.name), recompress.Progress(io.StringIO()), rest=0)
        subprocess.run(["sync", "-f", path], check=True)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(list(recompress.pieces(path)), [])


if __name__ == "__main__":
    unittest.main()
