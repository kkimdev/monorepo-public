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
reviewed asset rewrites: those that remove the prompts, and a fix carried
until its upstream release. Each rewrite is located by the text it replaces,
which must occur exactly once in the whole archive, so a future release with
changed assets fails the build instead of silently skipping the patch;
renaming the chunk is fine, changing that text is not.
"""

import hashlib
import json
from pathlib import Path
import struct
import sys


# Each entry is an (old, new) replacement. The old text is the smallest
# stable snippet of the site and must occur exactly once across the
# main-process chunks (out/main/**.js).
#
# Nix owns Orca's version, so its own updater cannot install anything: the
# staged install lands in the read-only store. Silence the two paths that
# surface an "update available" prompt on their own - the orca.dev
# "what's new" nudge and the background release check - while leaving the
# manual "Check for updates" menu path (checkForUpdatesFromMenu) working.
# Returning right after the opening brace keeps the rest of the body
# syntactically intact (now unreachable) and survives bundle-local renames.
#
# The outline query is stablyai/orca#98196: chat databases older than
# journal_items_outline_source never get that index, and the fallback read
# every visible row of a chat (gigabytes in a long one) when only root rows
# carry an outline source.
PATCHES = (
    ("async checkForUpdateNudge(){", "async checkForUpdateNudge(){return;"),
    (
        "runBackgroundUpdateCheck(e=this.getPersistedPendingUpdateNudgeId()){",
        "runBackgroundUpdateCheck(e=this.getPersistedPendingUpdateNudgeId()){return!1;",
    ),
    (
        "INDEXED BY journal_items_visible_position WHERE session_id=? AND epoch=? AND hidden=0\n"
        "    AND outline_source_json IS NOT NULL",
        "INDEXED BY journal_items_root_position WHERE session_id=? AND epoch=? AND hidden=0 AND root=1\n"
        "    AND outline_source_json IS NOT NULL",
    ),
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

    # Locate each rewrite by its old text across the main-process chunks. It
    # must occur exactly once in total; anything else means the asset changed
    # shape and needs a human re-review.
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
    # order, so several rewrites in one file compose.
    pending = {}
    for old, new in patches:
        total = sum(text.count(old) for _, _, text in chunks)
        assert total == 1, (
            f"Re-evaluate Orca {metadata['version']} asset compatibility: {old!r} "
            f"occurs {total} time(s) across out/main chunks"
        )
        relative, entry, _ = next(c for c in chunks if old in c[2])
        key = str(relative)
        text = pending[key][1] if key in pending else next(t for r, _, t in chunks if str(r) == key)
        assert text.count(new) == 0, f"Already patched: {old!r} in {relative}"
        text = text.replace(old, new, 1)
        assert text.count(new) == 1, f"Expected one patched route: {old!r} in {relative}"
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
    print(f"Patched Orca {metadata['version']}: desktop entry and {len(patches)} rewrites")


if __name__ == "__main__":
    patch(*sys.argv[1:])
