"""Compress what btrfs left uncompressed (`cros clean`). See ../DESIGN.md.

btrfs compresses new writes only, gives up on a file whose data once did not
shrink, and cannot shrink a write of one 4 KiB block. So files from before
compression was on, and files that grow by small writes (chat logs, SQLite
databases), stay large. Writing them again in one go compresses them; the
contents do not change, and programs may keep using the files meanwhile.

Usage: recompress.py PATH...
"""

import fcntl
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time
import zlib

BLOCK = 4096
# btrfs compresses at most this much at once.
CHUNK = 128 << 10
# The most written between two rests, and the unit in which a file is judged.
PIECE = 128 << 20
# A piece is worth writing again when this much of it, in bytes and as a
# share, is uncompressed, and samples of that shrink to at most SHRINKS_TO.
MIN_RAW = 64 << 10
MIN_RAW_SHARE = 0.1
SHRINKS_TO = 0.75
SAMPLES = 4
# The kernel compresses and writes in its own threads, which a process
# priority does not reach. Resting this many times as long as each step took
# is what leaves the computer to others.
REST = 3
MAX_FILES = 500

FS_IOC_GETFLAGS = 0x80086601
# btrfs never compresses a file with this attribute (`chattr +C`).
NOCOW = 0x00800000
FS_IOC_FIEMAP = 0xC020660B
FIEMAP_HEADER = struct.Struct("=QQLLLL")
FIEMAP_EXTENT = struct.Struct("=QQQQQLLLL")
EXTENTS = 512
LAST, UNKNOWN, DELALLOC, ENCODED, INLINE, UNWRITTEN, SHARED = (
    0x1, 0x2, 0x4, 0x8, 0x200, 0x800, 0x2000)


def extents(descriptor):
    """Yields (offset, length, flags) of each extent of an open file."""
    start = 0
    while True:
        buffer = bytearray(FIEMAP_HEADER.size + EXTENTS * FIEMAP_EXTENT.size)
        FIEMAP_HEADER.pack_into(buffer, 0, start, 2**64 - 1 - start, 0, 0, EXTENTS, 0)
        fcntl.ioctl(descriptor, FS_IOC_FIEMAP, buffer)
        count = FIEMAP_HEADER.unpack_from(buffer)[3]
        for index in range(count):
            offset, _, length, _, _, flags, *_ = FIEMAP_EXTENT.unpack_from(
                buffer, FIEMAP_HEADER.size + index * FIEMAP_EXTENT.size)
            yield offset, length, flags
            start = offset + length
            if flags & LAST:
                return
        if not count:
            return


def can_compress(descriptor):
    flags = bytearray(8)
    fcntl.ioctl(descriptor, FS_IOC_GETFLAGS, flags)
    return not int.from_bytes(flags[:4], sys.byteorder) & NOCOW


def shrinks(descriptor, offsets):
    """Whether samples of the file at these offsets compress well."""
    stored = compressed = 0
    step = max(1, len(offsets) // SAMPLES)
    for offset in offsets[::step][:SAMPLES]:
        data = os.pread(descriptor, CHUNK, offset // CHUNK * CHUNK)
        size = blocks(len(data))
        stored += size
        compressed += min(size, blocks(len(zlib.compress(data, 1))))
    return stored > 0 and compressed <= stored * SHRINKS_TO


def blocks(size):
    return (size + BLOCK - 1) // BLOCK * BLOCK


def pieces(path):
    """Yields (start, length) of the parts of a file worth writing again."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return  # gone meanwhile, or not ours to read
    try:
        if not can_compress(descriptor):
            return
        size = os.fstat(descriptor).st_size
        raw, shared, offsets = {}, {}, {}
        for offset, length, flags in extents(descriptor):
            if flags & (UNKNOWN | DELALLOC | INLINE | UNWRITTEN):
                continue
            end = offset + length
            while offset < end:
                piece = offset // PIECE
                part = min(end, (piece + 1) * PIECE) - offset
                if flags & SHARED:
                    # Writing it again would end the sharing with other files.
                    shared[piece] = shared.get(piece, 0) + part
                elif not flags & ENCODED:
                    raw[piece] = raw.get(piece, 0) + part
                    offsets.setdefault(piece, []).append(offset)
                offset += part
        for piece, count in raw.items():
            start = piece * PIECE
            length = min(PIECE, size - start)
            if (count >= max(MIN_RAW, length * MIN_RAW_SHARE)
                    and count > shared.get(piece, 0)
                    and shrinks(descriptor, offsets[piece])):
                yield start, length
    except OSError:
        return
    finally:
        os.close(descriptor)


class Progress:
    """One line on a terminal, written over as the work goes on; nothing elsewhere."""

    def __init__(self, stream=sys.stderr):
        self.stream, self.shown = stream, 0.0
        self.on = stream.isatty()

    def show(self, text, now=False):
        if self.on and (now or time.monotonic() - self.shown >= 0.5):
            self.shown = time.monotonic()
            columns = shutil.get_terminal_size().columns
            self.stream.write("\r\x1b[K" + f"cros: {text}"[:columns - 1])
            self.stream.flush()

    def clear(self):
        if self.on:
            self.stream.write("\r\x1b[K")
            self.stream.flush()


def time_left(done, total, elapsed):
    minutes = elapsed / done * (total - done) / 60
    if minutes < 1:
        return "under a minute left"
    if minutes < 90:
        return f"about {minutes:.0f} min left"
    return f"about {minutes / 60:.1f} h left"


def short(path):
    """The path as the user writes it, with ~ for the home folder."""
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


def files(root):
    """Yields the regular files under root on its file system, each once."""
    device, seen = root.stat().st_dev, set()
    for folder, folders, names in os.walk(root):
        folders[:] = [name for name in folders
                      if os.lstat(os.path.join(folder, name)).st_dev == device]
        for name in names:
            path = os.path.join(folder, name)
            try:
                status = os.lstat(path)
            except OSError:
                continue
            if not os.path.isfile(path) or os.path.islink(path) or status.st_size < MIN_RAW:
                continue
            if status.st_nlink > 1:
                if status.st_ino in seen:
                    continue
                seen.add(status.st_ino)
            yield path, status.st_size


def steps(root, progress):
    """Yields (options, paths, bytes): the calls of btrfs that do the work."""
    batch, total = [], 0
    for count, (path, size) in enumerate(files(root), 1):
        progress.show(f"{short(root)}: checking, {count:,} files")
        if size > PIECE:
            for start, length in pieces(path):
                yield ["-s", str(start), "-l", str(length)], [path], length
            continue
        if not any(pieces(path)):
            continue
        batch.append(path)
        total += size
        if total >= PIECE or len(batch) >= MAX_FILES:
            yield [], batch, total
            batch, total = [], 0
    if batch:
        yield [], batch, total


def is_btrfs(path):
    return subprocess.run(["stat", "-f", "-c", "%T", path], capture_output=True,
                          text=True, check=False).stdout.strip() == "btrfs"


def stored(command, paths):
    """The bytes these files take on the disk now, or None."""
    result = subprocess.run([*command, "-b", *paths], capture_output=True, text=True, check=False)
    for line in result.stdout.splitlines():
        if line.startswith("TOTAL"):
            return int(line.split()[2])
    return None


def recompress(root, progress, rest=REST):
    """Writes the uncompressed parts under root again; returns the bytes freed."""
    sudo = [] if os.geteuid() == 0 else ["sudo"]
    # Root, because read-only files (the store, git objects) refuse their owner.
    defragment = [*sudo, shutil.which("btrfs"), "filesystem", "defragment", "-f", "-czstd"]
    compsize = [*sudo, shutil.which("compsize")]
    freed = failed = done_bytes = 0
    # All of them first, so that the end is known.
    work = list(steps(root, progress))
    total = sum(size for *_, size in work)
    started = time.monotonic()
    for options, paths, size in work:
        left = f"{time_left(done_bytes, total, time.monotonic() - started)}, " if done_bytes else ""
        progress.show(f"{short(root)}: {done_bytes * 100 // total}% of {total / 1e9:.1f} GB, "
                      f"{left}{max(freed, 0) / 1e9:.1f} GB freed", now=True)
        before = stored(compsize, paths)
        began = time.monotonic()
        done = subprocess.run([*defragment, *options, "--", *paths],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        took = time.monotonic() - began
        failed += done.returncode != 0
        after = stored(compsize, paths)
        if before is not None and after is not None:
            freed += before - after
        done_bytes += size
        time.sleep(took * rest)
    progress.clear()
    if failed:
        print(f"cros: {short(root)}: {failed} step(s) incomplete (files that went away meanwhile are normal)",
              file=sys.stderr)
    return freed


def main(arguments):
    os.nice(19)
    os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
    progress = Progress()
    for argument in arguments:
        root = Path(argument)
        if not root.is_dir() or not is_btrfs(root):
            continue
        print(f"cros: compressing {short(root)} (slowly; Ctrl-C is safe)", file=sys.stderr, flush=True)
        print(f"cros: {short(root)}: {max(recompress(root, progress), 0) / 1e9:.1f} GB freed", file=sys.stderr, flush=True)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        print(file=sys.stderr)
        sys.exit(130)
