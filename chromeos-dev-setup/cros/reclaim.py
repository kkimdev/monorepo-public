"""Reclaim space from btrfs (`cros clean`): compress, then share equal files. See ../DESIGN.md.

btrfs compresses new writes only, gives up on a file whose data once did not
shrink, and cannot shrink a write of one 4 KiB block. So files from before
compression was on, and files that grow by small writes (chat logs, SQLite
databases), stay large. Writing them again in one go compresses them; the
contents do not change, and programs may keep using the files meanwhile.

Files with equal contents then share one copy on the disk. The kernel compares
them itself before it shares anything, and a later write to one of them gets
its own blocks, so nothing tells the files apart from separate ones.

Usage (as root): reclaim.py FOLDER    everything below it on its file system
"""

import collections
import fcntl
import hashlib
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
FIDEDUPERANGE = 0xC0189436
DEDUPE_HEADER = struct.Struct("=QQHHL")
DEDUPE_TARGET = struct.Struct("=qQQlL")
# The most the kernel compares in one call.
DEDUPE_LENGTH = 16 << 20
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


def sample(path, size):
    """(digest of a few blocks, place on the disk) of a file, or None."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not can_compress(descriptor):
            return None  # its blocks cannot be shared with ordinary files
        header = FIEMAP_HEADER.size
        first = bytearray(header + FIEMAP_EXTENT.size)
        FIEMAP_HEADER.pack_into(first, 0, 0, 2**64 - 1, 0, 0, 1, 0)
        fcntl.ioctl(descriptor, FS_IOC_FIEMAP, first)
        digest = hashlib.blake2b()
        for offset in (0, size // 3, size * 2 // 3, max(0, size - BLOCK)):
            digest.update(os.pread(descriptor, BLOCK, offset // BLOCK * BLOCK))
        return digest.digest(), FIEMAP_EXTENT.unpack_from(first, header)[1]
    except OSError:
        return None
    finally:
        os.close(descriptor)


def equal_files(root, progress):
    """Yields (paths, bytes): files that look equal and do not share their blocks yet."""
    sizes = collections.defaultdict(list)
    for count, (path, size) in enumerate(files(root), 1):
        progress.show(f"looking for equal files, {count:,} files")
        sizes[size].append(path)
    candidates = [(size, paths) for size, paths in sizes.items() if len(paths) > 1]
    total, count = sum(len(paths) for _, paths in candidates), 0
    for size, paths in candidates:
        groups = collections.defaultdict(dict)
        for path in paths:
            count += 1
            progress.show(f"comparing files of equal size, {count * 100 // total}% of {total:,}")
            if found := sample(path, size):
                groups[found[0]].setdefault(found[1], path)
        for places in groups.values():
            first, *others = places.values()
            for start in range(0, len(others), MAX_FILES):
                part = others[start:start + MAX_FILES]
                yield [first, *part], size * len(part)


def sharing_steps(root, progress):
    """Yields (group lengths, paths, bytes): groups of equal files, many at once."""
    lengths, batch, total = [], [], 0
    for paths, size in equal_files(root, progress):
        lengths.append(len(paths))
        batch += paths
        total += size
        if total >= PIECE or len(batch) >= MAX_FILES:
            yield lengths, batch, total
            lengths, batch, total = [], [], 0
    if batch:
        yield lengths, batch, total


def share(paths, *lengths):
    """Shares blocks within each group of equal files; whether every file could be tried."""
    complete, start = True, 0
    for length in lengths:
        complete = share_group(paths[start:start + length]) and complete
        start += length
    return complete


def share_group(paths):
    """Makes files share the blocks of the first one as far as they are equal."""
    complete = True
    try:
        source = os.open(paths[0], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        size = os.fstat(source).st_size
        for path in paths[1:]:
            try:
                target = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                complete = False
                continue
            try:
                if os.fstat(target).st_size == size:
                    complete = share_blocks(source, target, size) and complete
            except OSError:
                complete = False
            finally:
                os.close(target)
    finally:
        os.close(source)
    return complete


def share_blocks(source, target, size):
    """Shares until the files differ; False when the kernel refuses these files."""
    offset = 0
    while offset < size:
        request = bytearray(DEDUPE_HEADER.size + DEDUPE_TARGET.size)
        DEDUPE_HEADER.pack_into(request, 0, offset, min(DEDUPE_LENGTH, size - offset), 1, 0, 0)
        DEDUPE_TARGET.pack_into(request, DEDUPE_HEADER.size, target, offset, 0, 0, 0)
        fcntl.ioctl(source, FIDEDUPERANGE, request)
        _, _, shared, status, _ = DEDUPE_TARGET.unpack_from(request, DEDUPE_HEADER.size)
        if status < 0:
            return False
        if status or not shared:
            return True  # the contents differ here: nothing was shared
        offset += shared
    return True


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


def files(root):
    """Yields the regular files under root on its file system, each once."""
    device, seen, folders = root.stat().st_dev, set(), [root]
    while folders:
        try:
            entries = list(os.scandir(folders.pop()))
        except OSError:
            continue  # gone meanwhile
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    # Other file systems and subvolumes (/proc, /tmp) are other devices.
                    if entry.stat(follow_symlinks=False).st_dev == device:
                        folders.append(entry.path)
                    continue
                if not entry.is_file():
                    continue
                status = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if status.st_size < MIN_RAW:
                continue
            if status.st_nlink > 1:
                if status.st_ino in seen:
                    continue
                seen.add(status.st_ino)
            yield entry.path, status.st_size


def compression_steps(root, progress):
    """Yields (options, paths, bytes): the calls of btrfs that do the work."""
    batch, total = [], 0
    for count, (path, size) in enumerate(files(root), 1):
        progress.show(f"checking, {count:,} files")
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


def compress(paths, *options):
    """Writes files again, compressed; whether all of them succeeded."""
    return subprocess.run(
        [shutil.which("btrfs"), "filesystem", "defragment", "-f", "-czstd", *options, "--", *paths],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode == 0


def work_off(verb, work, act, progress, rest=REST):
    """Calls act(paths, *options) for each (options, paths, bytes), resting between; returns the bytes freed."""
    compsize = [shutil.which("compsize")]
    freed = failed = done_bytes = 0
    total = sum(size for *_, size in work)
    started = time.monotonic()
    for options, paths, size in work:
        left = f"{time_left(done_bytes, total, time.monotonic() - started)}, " if done_bytes else ""
        progress.show(f"{verb}, {done_bytes * 100 // total}% of {total / 1e9:.1f} GB, "
                      f"{left}{max(freed, 0) / 1e9:.1f} GB freed", now=True)
        before = stored(compsize, paths)
        began = time.monotonic()
        failed += not act(paths, *options)
        took = time.monotonic() - began
        after = stored(compsize, paths)
        if before is not None and after is not None:
            freed += before - after
        done_bytes += size
        time.sleep(took * rest)
    progress.clear()
    if failed:
        print(f"cros: {failed} step(s) incomplete (files that went away meanwhile are normal)",
              file=sys.stderr)
    return freed


def main(root):
    if not is_btrfs(root):
        return
    os.nice(19)
    os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
    progress = Progress()
    # Compression first: writing a file again would end its sharing. Each list
    # is complete before its work begins, so that the end is known.
    print("cros: compressing what btrfs left uncompressed (slowly; Ctrl-C is safe)",
          file=sys.stderr, flush=True)
    freed = work_off("compressing", list(compression_steps(root, progress)), compress, progress)
    print(f"cros: compression freed {max(freed, 0) / 1e9:.1f} GB", file=sys.stderr, flush=True)
    print("cros: sharing equal files (slowly; Ctrl-C is safe)", file=sys.stderr, flush=True)
    freed = work_off("sharing", list(sharing_steps(root, progress)), share, progress)
    print(f"cros: sharing freed {max(freed, 0) / 1e9:.1f} GB", file=sys.stderr, flush=True)


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]))
    except KeyboardInterrupt:
        print(file=sys.stderr)
        sys.exit(130)
