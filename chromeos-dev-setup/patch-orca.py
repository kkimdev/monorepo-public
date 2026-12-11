#!/usr/bin/env python3
"""Keep Orca usable as the package Nix builds on Crostini.

Electron's native Wayland app ID and X11 class must match orca-ide.desktop.
Remove that part after stablyai/orca#29172 is released.

Copies need no patch: Orca publishes every programmatic copy (copy buttons,
terminal copies, OSC 52) through its orca-wayland-clipboard helper, which
reaches the ChromeOS clipboard through sommelier-rs's ext-data-control-v1.

Nix owns Orca's version, so its updater can never install the release it
offers, and the prompts it raises on its own are noise. PATCHES lists the
reviewed asset rewrites that remove them, each pinned to its asset's
fingerprint, so a future release with changed assets must be reviewed
before it replaces an installed package.
"""

import hashlib
import json
from pathlib import Path
import struct
import sys


# Each entry is an archive path prefix whose final component omits the build
# hash, the asset's SHA-256, and its (old, new) replacements.
#
# Nix owns Orca's version, so its own updater cannot install anything: the
# staged install lands in the read-only store. Silence the two paths that
# surface an "update available" prompt on their own - the orca.dev
# "what's new" nudge and the background release check - while leaving the
# manual "Check for updates" menu path (checkForUpdatesFromMenu) working.
PATCHES = (
    (
        "out/main/index",
        "322041c3a3435b9188cf561597d2cb758ae5e2ee4051e2b912dae60d29492223",
        (
            (
                "async checkForUpdateNudge(){if(!H.app.isPackaged||this.nudgeCheckInFlight)return;",
                "async checkForUpdateNudge(){return;",
            ),
            (
                "runBackgroundUpdateCheck(e=this.getPersistedPendingUpdateNudgeId()){if(",
                "runBackgroundUpdateCheck(e=this.getPersistedPendingUpdateNudgeId()){return!1;if(",
            ),
        ),
    ),
)


def patch(archive, desktop, patches=PATCHES):
    archive, desktop = Path(archive), Path(desktop)
    desktop_name = desktop.name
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
    previous = metadata.get("desktopName")
    assert previous in (None, desktop_name), f"Unexpected desktopName: {previous!r}"
    if previous is None:
        metadata["desktopName"] = desktop_name
        replacement = (json.dumps(metadata, separators=(",", ":")) + "\n").encode()
        replace_entry(package_entry, "package.json", replacement)

    for path_prefix, expected_hash, routes in patches:
        directory, _, prefix = path_prefix.rpartition("/")
        files = header
        for part in directory.split("/"):
            files = files["files"].get(part, {"files": {}})
        matches = [
            (name, entry) for name, entry in files["files"].items()
            if name.startswith(prefix) and name.endswith(".js")
            and entry.get("integrity", {}).get("hash") == expected_hash
        ]
        assert len(matches) == 1, (
            f"Re-evaluate Orca {metadata['version']} asset compatibility: {path_prefix}"
        )
        name, entry = matches[0]
        relative = Path(directory) / name
        original = read_entry(entry, relative)
        assert hashlib.sha256(original).hexdigest() == expected_hash, f"Unexpected asset: {name}"
        text = original.decode()
        for old, new in routes:
            assert text.count(old) == 1, f"Expected one replacement route: {name}"
            text = text.replace(old, new)
        replace_entry(entry, relative, text.encode())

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
    print(f"Patched Orca {metadata['version']}: desktop identity")


if __name__ == "__main__":
    patch(*sys.argv[1:])
