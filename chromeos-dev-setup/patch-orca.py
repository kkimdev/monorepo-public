#!/usr/bin/env python3
"""Keep Orca usable as the package Nix builds on Crostini.

Electron's native Wayland app ID and X11 class match orca-ide.desktop
upstream since stablyai/orca#64034 (Orca 1.4.307). What remains is the
launcher entry: llm-agents' package still declares StartupWMClass=orca,
so the desktop file's class is aligned to the window's here. Remove this
part once llm-agents ships startupWMClass = "orca-ide".

Copies need no patch: Orca publishes every programmatic copy (copy buttons,
terminal copies, OSC 52) through its orca-wayland-clipboard helper, which
reaches the ChromeOS clipboard through sommelier-rs's ext-data-control-v1.

Nix owns Orca's version, so its updater can never install the release it
offers, and the prompts it raises on its own are noise. PATCHES lists the
reviewed asset rewrites that remove them. Each rewrite is located by a
stable anchor that must occur exactly once in the whole archive, so a
future release with changed assets fails the build instead of silently
skipping the patch; renaming the chunk is fine, dropping the anchor is not.
"""

import hashlib
import json
from pathlib import Path
import struct
import sys


# Each entry is an (anchor, insertion) rewrite: insert the early return
# immediately after the anchor. The anchor is the smallest stable snippet
# of the site and must occur exactly once across the main-process chunks
# (out/main/**.js). Inserting right after the opening brace keeps the
# rest of the body syntactically intact (now unreachable) and survives
# bundle-local renames in the guard that follows.
#
# Nix owns Orca's version, so its own updater cannot install anything: the
# staged install lands in the read-only store. Silence the two paths that
# surface an "update available" prompt on their own - the orca.dev
# "what's new" nudge and the background release check - while leaving the
# manual "Check for updates" menu path (checkForUpdatesFromMenu) working.
PATCHES = (
    ("async checkForUpdateNudge(){", "return;"),
    ("runBackgroundUpdateCheck(e=this.getPersistedPendingUpdateNudgeId()){", "return!1;"),
)


def patch(archive, desktop, patches=PATCHES):
    archive, desktop = Path(archive), Path(desktop)
    window_class = desktop.stem
    payload = archive.read_bytes()
    size_payload, header_size = struct.unpack_from("<II", payload)
    assert size_payload == 4, "Unexpected ASAR size header"
    json_size = struct.unpack_from("<I", payload, 12)[0]
    header = json.loads(payload[16:16 + json_size])
    content = payload[8 + header_size:]
    appended = bytearray()
    unpacked_writes = []
    unpacked_root = archive.with_name(archive.name + ".unpacked")

    def read_entry(entry, relative):
        if entry.get("unpacked"):
            original = (unpacked_root / relative).read_bytes()
        else:
            start = int(entry["offset"])
            original = content[start:start + entry["size"]]
        assert len(original) == entry["size"], f"Truncated ASAR entry: {relative}"
        integrity = entry["integrity"]
        assert integrity["algorithm"] == "SHA256", "Unsupported ASAR integrity"
        assert hashlib.sha256(original).hexdigest() == integrity["hash"], f"Invalid ASAR integrity: {relative}"
        return original

    def replace_entry(entry, relative, replacement):
        # Preserve offsets for all original packed entries. Unpacked resources
        # remain unpacked and keep their physical path and file mode.
        if entry.get("unpacked"):
            unpacked_writes.append((unpacked_root / relative, replacement))
        else:
            entry["offset"] = str(len(content) + len(appended))
            appended.extend(replacement)
        entry["size"] = len(replacement)
        integrity = entry["integrity"]
        block_size = integrity["blockSize"]
        integrity["hash"] = hashlib.sha256(replacement).hexdigest()
        integrity["blocks"] = [
            hashlib.sha256(replacement[i:i + block_size]).hexdigest()
            for i in range(0, len(replacement), block_size)
        ]

    package_entry = header["files"]["package.json"]
    metadata = json.loads(read_entry(package_entry, "package.json"))
    assert metadata["name"] == "orca", "Unexpected application metadata"

    # Locate each rewrite by its anchor across the main-process chunks.
    # The anchor, the old text it introduces, and the new text must each
    # occur exactly once in total, in a single file; anything else means
    # the asset changed shape and needs a human re-review.
    def main_chunks(files, prefix=""):
        for name, entry in files.get("files", {}).items():
            relative = Path(prefix) / name if prefix else Path(name)
            if "files" in entry:
                yield from main_chunks(entry, str(relative))
            elif name.endswith(".js") and str(relative).startswith("out/main/"):
                yield relative, entry

    chunks = [(relative, entry, read_entry(entry, str(relative)).decode())
              for relative, entry in main_chunks(header)]
    # relative path -> (entry, current text). Rewrites are applied in
    # order, so several anchors in one file compose.
    pending = {}
    for anchor, insertion in patches:
        total = sum(text.count(anchor) for _, _, text in chunks)
        assert total == 1, (
            f"Re-evaluate Orca {metadata['version']} asset compatibility: {anchor!r} "
            f"occurs {total} time(s) across out/main chunks"
        )
        relative, entry, _ = next(c for c in chunks if anchor in c[2])
        key = str(relative)
        text = pending[key][1] if key in pending else next(t for r, _, t in chunks if str(r) == key)
        patched = anchor + insertion
        assert text.count(patched) == 0, f"Already patched: {anchor!r} in {relative}"
        text = text.replace(anchor, patched, 1)
        assert text.count(patched) == 1, f"Expected one patched route: {anchor!r} in {relative}"
        pending[key] = (entry, text)
    for relative, (entry, new_text) in pending.items():
        replace_entry(entry, relative, new_text.encode())

    lines = desktop.read_text().splitlines(keepends=True)
    matches = [i for i, line in enumerate(lines) if line.startswith("StartupWMClass=")]
    assert len(matches) == 1, "Expected one desktop window class"
    index = matches[0]
    previous_class = lines[index].split("=", 1)[1].strip()
    assert previous_class in ("orca", window_class), f"Unexpected window class: {previous_class!r}"
    lines[index] = f"StartupWMClass={window_class}\n"

    # Validate the complete patch before writing any output. Nix then publishes
    # the whole package only when every build/fixup check has succeeded.
    for path, replacement in unpacked_writes:
        path.chmod(path.stat().st_mode | 0o200)
        path.write_bytes(replacement)
    encoded = json.dumps(header, separators=(",", ":")).encode()
    string_payload = struct.pack("<I", len(encoded)) + encoded + b"\0" * (-len(encoded) % 4)
    header_pickle = struct.pack("<I", len(string_payload)) + string_payload
    archive.chmod(archive.stat().st_mode | 0o200)
    archive.write_bytes(struct.pack("<II", 4, len(header_pickle)) + header_pickle + content + appended)
    desktop.chmod(desktop.stat().st_mode | 0o200)
    desktop.write_text("".join(lines))
    print(f"Patched Orca {metadata['version']}: desktop entry and update prompts")


if __name__ == "__main__":
    patch(*sys.argv[1:])
