# chromeos-dev-setup design

This document records how the setup is structured and why. It was decided
topic by topic in November 2026; the "Decisions" section lists each choice
with the alternatives that lost.

## Requirements

- One maintainer writes this repository; other users only consume `main`.
  Pushing to `main` is a release.
- Machines need not be identical. The maintainer refreshes dependencies and
  syncs; other users run whatever `main` pins.
- Updating must be one command for users and an easy periodic routine for the
  maintainer.
- Platform: Google's default Debian on ChromeOS (Crostini/Baguette), x86_64.
- Keep one owner for each piece of state, prefer platform-native mechanisms,
  and make removal of a setting remove it from every machine.

## Layout

```text
chromeos-dev-setup/
  setup.bash          bootstrap: clone when piped, prerequisites, Nix,
                      `cros apply`, then a Debian upgrade
  flake.nix           pure flake; inputs include `host` (per-user data)
  flake.lock
  home.nix            Home Manager configuration shared by all users
  host-example/       example host data used by CI and pure evaluation
  cros/               the `cros` CLI and its zsh completion (Nix package,
                      installed by Home Manager)
  system/             local Debian package `cros-dev-system`
  patch-orca.py       Orca desktop entry, update-prompt and outline-query patches
  memory-recorder.py  per-cgroup memory recorder (user service)
  orca-ui-priority.ts CPU priority for the Orca UI (opt-in via local.nix, Bun)
  orca-hang-watch.ts Evidence when Orca hangs (opt-in via local.nix, Bun)
  workarounds.json    upstream workarounds and their removal conditions
  tests/
nixpkgs/kakaotalk/    referenced by relative path
.github/workflows/chromeos-dev-setup.yml
```

## Per-user host data

`~/.config/cros/host/` is outside the repository and is injected as the flake
input `host` (`flake = false`):

- `host.json`, written only by `cros apply` (atomic replace):
  `username`, `homeDirectory`, `checkout` (repository root), `gtk3Cache`,
  `gtk4Path`, `maintainer` (bool, preserved across rewrites).
- `local.nix` (optional): a Home Manager module for per-user additions.

The repository default `path:./host-example` makes evaluation pure and gives CI
a user named `ci`. Every build passes
`--override-input host path:$HOME/.config/cros/host`; Home Manager's activation
refuses a USER/HOME mismatch, so a build that forgets the override cannot be
activated by accident.

Git identity is not managed: users set it in their own `~/.gitconfig`. Only
`cros bump` needs it (it commits), and it checks before changing anything.
Home Manager keeps shared Git settings in `~/.config/git/config`.

## Builds

The flake is evaluated from the checkout itself:
`git+file://<checkout>?dir=chromeos-dev-setup`. Consequences:

- Evaluation is pure (`system = "x86_64-linux"`, no `--impure`, no host paths).
- There is one nixpkgs: the official `NixOS/nixpkgs` `nixpkgs-unstable` that
  llm-agents pins (`nixpkgs.follows = "llm-agents/nixpkgs"`), so llm-agents'
  binary cache matches and no second package set is installed. It moves with
  `cros bump llm-agents`; `cros bump nixpkgs` matches nothing.
- `flake.lock` is read in place. `cros bump` writes the updated lock to a
  candidate file beside it (`--output-lock-file`) and renames that over
  `flake.lock` only after validating it, never truncating the real lock in
  place: a stop that no trap can catch (SIGKILL, VM stop, power loss) then
  leaves the previous lock intact. The next `bump` removes any orphaned
  candidate and restores an empty or invalid lock from `HEAD` before it
  insists on a clean checkout, so one interrupted bump cannot wedge every
  later command.
- `nixpkgs/kakaotalk` is the input `path:../nixpkgs/kakaotalk`, so a change to
  the package ships with the commit that makes it, without a lock bump.
- New files must be tracked by Git (`git add`) to be visible to Nix.
- Sparse checkouts must include every repository path the flake reads.
  `cros apply` derives them from the relative `path` inputs in `flake.lock`, so
  a new in-repo package needs no list update. Shallow, sparse clones evaluate
  correctly, and `cros` itself builds before those paths exist (inputs are
  fetched lazily) (verified).
- Flake references are plain directories (`<checkout>/chromeos-dev-setup`),
  which Nix resolves to `git+file://…?dir=chromeos-dev-setup`; no URL is built
  by hand.

## System configuration: local Debian package

Root-owned configuration is the local package `cros-dev-system`, built by Nix
(`packages.x86_64-linux.system-deb`, `dpkg-deb`) and installed with
`apt-get install --allow-downgrades <deb>` whenever the built version differs
from the installed one. The version embeds a hash of `system/` (the package
tree and the recipe that builds it).

- `Depends`: `uidmap cros-im btrfs-progs e2fsprogs curl ca-certificates git xz-utils python3`
- `Conflicts`: `vim vim-tiny command-not-found` (removes them)
- Files live in vendor directories so they are package-owned, not conffiles:
  `/usr/lib/udev/rules.d/51-cros-android.rules`,
  `/usr/lib/tmpfiles.d/00-cros-tmp.conf` (sorts before systemd's `tmp.conf`, so
  its `/tmp` line wins), `/usr/lib/systemd/system/tmp.mount.d/50-cros-disk-backed.conf`,
  and the two settings scripts `nix-daemon-settings` and `root-mount`.
- Debian security and stable updates: Crostini's image lists only
  `<codename> main`, so security fixes would wait for point releases.
  `/usr/lib/cros-dev-system/debian-sources` writes
  `/etc/apt/sources.list.d/cros-dev-debian.list` with `<codename>-security` and
  `<codename>-updates` (codename from `/etc/os-release`), skipping a suite that
  another enabled binary source already provides (a one-line `deb` entry, or a
  deb822 stanza with `Types: deb` that is not `Enabled: no`; `deb-src` entries
  and comments do not count). `postinst` runs it, and the apt hook
  `/etc/apt/apt.conf.d/50cros-dev-system` (`APT::Update::Pre-Invoke`, never
  fatal) reruns it before every update, so a Debian release upgrade follows
  automatically; apt reads its sources before the hook, so a change applies from
  the next update.
- The same apt file sets `APT::Keep-Downloaded-Packages "false"`: `apt-get`
  (used by `cros sync`) deletes downloaded `.deb` files after a successful
  install, as `apt` already does, so `/var/cache/apt/archives` does not grow.
- Store deduplication: `/usr/lib/cros-dev-system/nix-daemon-settings` keeps
  `auto-optimise-store = true` in `/etc/nix/nix.custom.conf`. It must be the
  daemon's configuration, not `home.nix`'s `nix.settings` (that writes
  `~/.config/nix/nix.conf`, which the client reads but the daemon, the process
  that adds store paths, does not). Determinate Nix's `nix.conf` ends with
  `!include nix.custom.conf`, so the setting survives Nix upgrades; the script
  replaces any `auto-optimise-store` line, so its value is the effective one,
  and restarts `nix-daemon` when the file changes.
- Root filesystem compression:
  `/usr/lib/cros-dev-system/root-mount` owns the root entry of `/etc/fstab`
  (`<device> / btrfs rw,relatime,compress=zstd:3 0 0`). Crostini ships no
  fstab and boots from the kernel command line, so `systemd-remount-fs` has
  nothing to apply; the script also remounts `/` immediately, so `cros apply`
  is enough and the next boot repeats it. The entry names the device node
  instead of a UUID because every Crostini VM creates its own image. btrfs
  compression is filesystem-wide but applies to new writes only: existing
  files keep their extents until rewritten, which is why the space is
  reclaimed gradually (`cros clean` compresses what stayed uncompressed). `/tmp` is the same filesystem but its
  subvolume is `chattr +C` (below), so build scratch stays uncompressed.
- `/dev/shm` limit: `cros-dev-shm-size.service` remounts `/dev/shm` with
  `size=25%` early in every boot (`sysinit.target`), and `postinst` runs it so
  `cros apply` is enough. The kernel resolves the percentage at mount time, so
  the limit follows the RAM installed at that boot. The kernel default of 50%
  assumes the other half stays available, which is not true here: ChromeOS
  takes back part of the VM's RAM, there is no swap, and killing a process does
  not free tmpfs files. On 2027-01-01 build output there reached 17 GB and left
  about 1 GB for everything else. Put large scratch files in `/tmp` (disk).
- `postinst configure`: creates the btrfs subvolume `/var/lib/tmp` with a
  MemTotal/2 quota and no-CoW, enables the Nix daemon and root mount settings,
  writes the Debian sources, then reloads systemd and udev when they are
  running. The two settings steps only warn on failure: an install must not
  fail because Nix is absent or `/` is not btrfs.
- `postrm`: removes the generated sources file, the setting lines it added to
  `/etc/nix/nix.custom.conf` and the root entry in `/etc/fstab` (deleting the
  fstab only when nothing but whitespace is left), then reloads systemd and
  udev; it never deletes `/var/lib/tmp`.

Verified in a `debian:trixie` container: `Depends` installs, `Conflicts`
removes `vim-tiny`, `dpkg -S` reports ownership, a file dropped in a newer
version is removed on upgrade and restored on downgrade, `apt purge` leaves
nothing, the `00-` tmpfiles name wins over systemd's `tmp.conf`, and the
managed Nix and fstab lines are added once, survive a reconfigure, and are
removed again without touching foreign lines.

Only user-specific or Nix-level steps remain in `setup.bash`: the `render`
group, installing Nix, and ensuring `trusted-users` includes the user (restart
`nix-daemon` only when that line changes). It also installs `cros-im` up front,
because `cros apply` records its GTK paths before installing the system
package, and after `cros apply` it upgrades Debian once (`update`,
`full-upgrade`, `autoremove`), when the security and updates suites are in
place.

Piped into bash (`curl … | bash`, the README's install command), it has no
file of its own: after the user, architecture, and device checks it installs
git if missing, clones the repository shallow and sparse to
`~/workspaces/monorepo-public` (or reuses that checkout), and reruns itself
from there. The body is a `main` function called on the last line, so bash
has read the whole script before any command can read the piped stdin.

## The `cros` CLI

| Command | Effect |
| --- | --- |
| `cros sync` | Requires a clean `main`; `git pull --ff-only`, `apt-get update/full-upgrade/autoremove`, `determinate-nixd upgrade`, then `apply`. |
| `cros apply` | Add sparse paths, build the system package, refresh host data, build Home Manager, then install the system package if changed, activate Home Manager, link that generation's GPU drivers if `/run/opengl-driver` points elsewhere (Home Manager's `non-nixos-gpu-setup`, which needs sudo; Home Manager itself only warns), and start inactive desktop services (units systemd has not loaded are skipped). A failed build changes nothing on the system; if a build or activation fails (or is interrupted), the previous host data is restored, so the machine keeps following its previous checkout. |
| `cros check` | Build the system package and the Home Manager configuration without installing or activating anything, then report whether this machine already runs that build (installed package version, active Home Manager generation, GPU driver link). |
| `cros audit` | Report what drifted or got worse without a build: third-party inputs the lock took before the 7-day cooldown, package downgrades between the previous and active generation, and Debian security updates `sync` has not installed yet. Exits 1 when it finds any. Uses only local data. |
| `cros bump [--no-cooldown] [input…]` | Maintainer: first repairs leftovers of an interrupted earlier bump (orphan candidate/restore temporaries, an empty or invalid `flake.lock` restored from `HEAD`), then requires a clean `main` and a Git identity; `git pull --ff-only` (so the commit can be published), update the inputs with a 7-day cooldown (below) into a candidate lock that is validated and renamed over `flake.lock`, `apply`, print input and package-version changes and workaround status, commit only `flake.lock`. When inputs are already current but the pull brought commits, it applies them. Does not push. |
| `cros publish` | Maintainer: requires a clean `main` that is ahead of and descends from `origin/main`; push. |
| `cros clean` | Delete generations older than 14 days (recent ones stay for rollback), collect garbage, optimise the store. `auto-optimise-store` keeps the store optimised between runs. Last, compress what btrfs stored uncompressed, let equal files share their blocks, and balance data chunks when unallocated space is low (below). |
| `cros reset [--hard]` | Start inactive desktop services; `--hard` restarts them (closes GUI apps). |
| `cros browse [dir]` | Resolve `dir` (default: current folder) to an absolute path and send it as a `file://` URL to the host through `garcon --client --url`. The ChromeOS browser lists the folder. The Files app cannot be opened at a folder this way: the host rejects `chrome://` and `chrome-extension://` URLs, and `--selectfile` only opens a picker. Paths under `/mnt/shared/MyFiles` are sent as `/mnt/chromeos/MyFiles/...`, the host's name for My files: a marker file written under the guest path appeared in the host's Downloads picker. The host cannot map other `/mnt/shared` folders (the guest's `/mnt/shared/LinuxFiles` is not the home folder), so they are refused with the host's error. |

One table in `cros.bash` lists the commands; `cros --help`, dispatch, and the
zsh completion (`cros/_cros`, via `cros __commands`) all read it. `--help`
after any command prints help without running the command.

Compression in `clean` (`cros/reclaim.py`): btrfs compresses new writes
only, gives up on a file whose data once did not shrink, and cannot shrink a
write of a single 4 KiB block. Files from before compression was on, and files
that grow by small writes (Orca's SQLite database, Codex and Claude logs), so
stay uncompressed: on one machine the database held 7 GB in 12 GB, and 2.3 GB
after this step. `btrfs filesystem defragment -czstd` writes the data again in
large pieces; contents do not change and programs may keep the files open.

- Everything on the root file system is a target; there is no list of folders to
  keep up to date. The first list (the store and three applications) missed a
  12 GB gateway database and 25 GB of build caches. Other file systems and
  subvolumes, such as `/tmp`, are not entered.
- Only parts worth it are written: each 128 MiB piece needs uncompressed
  extents (FIEMAP) for at least 10% of it, and samples of them must shrink by a
  quarter. Media, archives, and `chattr +C` files are left alone, and a second
  run finds little. Parts shared with other files (reflinks) stay, because
  writing them again would end the sharing.
- It must not be felt. The process runs at idle priority, but the kernel
  compresses and writes in its own threads, which that does not reach, so each
  piece is flushed and followed by a rest three times as long. Checking a
  busy machine with 420,000 files over 64 KiB took 18 minutes, and the first
  run can take hours, so a terminal shows how far it is and the time left;
  interrupting it loses nothing that was done.
- It is not on a timer: `clean` also deletes old generations, which are the way
  back from a bad update.

Then equal files share their blocks. The store's own deduplication does not
reach the rest of the disk, where worktrees, build caches, and experiments hold
the same files many times: an estimate on one machine was 89 GB before
compression, in 160,000 extra copies.

- Hard links, which the store uses, would tie files together for later writes.
  btrfs reflinks do not: a write to one file gets its own blocks. The kernel's
  `FIDEDUPERANGE` compares the contents itself before sharing, with both files
  locked, so a wrong guess or a file in use costs time but no data. Times,
  modes, and inode numbers stay.
- Files of equal size (64 KiB and more) whose first block is not in the same
  place are guessed equal from four sampled blocks. Only whole files are looked
  for; `duperemove` and `bees` also find equal parts, but need a database of
  block hashes and, for `bees`, a daemon.
- It comes after compression, which would end the sharing, and rests the same
  way. New copies are not shared until the next run.

Then balancing (`rebalance` in `cros/reclaim.py`). btrfs hands the device out in
chunks of about 1 GiB; the part no chunk has yet is unallocated space. When it
runs out, metadata cannot grow and writes fail with ENOSPC although `df` still
shows free space. On one machine 502 of 512 GiB were allocated while 370 GiB were
used, and 102 data chunks were under 30% full. Compression and sharing leave the
chunks as they are; balancing moves the data out of the emptiest ones, which frees
the chunks. `df` hardly changes. The gain is unallocated space, which
`btrfs filesystem usage` reports as "Device unallocated".

- It runs only when unallocated space is under 5% of the device, and stops at 10%.
  Both are shares, so no size is written into the code. At 5%, a 512 GiB device
  has about 25 GiB unallocated: room for the file system to grow while the balance
  runs. The machine above (2%) qualifies.
- Data chunks only (`-d`), never metadata. The levels are 0, 10, 20, and 30% full,
  in that order, so each chunk freed costs the least data rewritten. Each call
  moves at most 5 chunks (`limit=5`), and each call is a step followed by a rest
  three times as long, as the other steps do.
- It ends at the goal, when no chunk is 30% full or less, or when a step frees no
  unallocated space. A step that gains nothing (its data went into a new chunk as
  large as the one freed) ends the run rather than repeating it.
- A balance that btrfs has running or paused is left alone and reported; the step
  does not fail. Ctrl-C or SIGTERM during a step cancels the balance, which keeps the
  chunks already moved, so a paused balance is never left behind. A SIGKILL cannot
  be handled: a balance it leaves paused is reported and left alone by the next run.
- An error, such as ENOSPC, prints a message and exits with status 1. The
  compression and sharing before it are kept.
- It comes last because compression and sharing change how full the chunks are.
  The balance then works from their result.

Update cooldown: `bump` moves each third-party GitHub input only to its
newest commit at least 7 days old, found through the GitHub commits API
(`until=<cutoff>` on the input's branch) and locked with
`--override-input`, which keeps the input's URL in `flake.nix`. When every
named input is pinned this way (the `nix flake lock` path, which takes the
flake as a positional argument — it has no `--flake` flag), the candidate
lock is built the same way and renamed over `flake.lock`. An input whose
locked commit is already newer stays. Path inputs (this repository) and GitHub
inputs owned by the owner of `origin` (sommelier-rs) update immediately, and
`--no-cooldown` skips the cooldown for urgent fixes. nixpkgs follows
llm-agents, so it is cooled down with it. Debian packages have no cooldown:
stable updates are conservative and security fixes should not wait.

`apply` and `bump` end with reminders. When the applied checkout is not on
`main` (for example a worktree applied with `apply --checkout` for testing),
the reminder names the command that returns to the primary checkout. On
maintainer machines on `main`, reminders report unpushed `bump` commits or a
last lock change older than 14 days.

Audit: `apply` prints reminders only when it runs, so a machine can sit on a
stale or unsoaked lock without anyone noticing. `audit` reports, from local
data only:

- Cooldown shortfall: for each third-party GitHub input, the soak between the
  commit it is locked at and the commit that last changed that revision in
  `flake.lock`. Under 7 days means the gate did not apply — `keep` and
  `--no-cooldown` leave no trace in the lock, and bound inputs (llm-agents
  carries nixpkgs) move newer than their own cooldown. Git history is the
  only record; a shallow clone falls back to the last lock commit.
- Downgrades: packages whose version went backwards between the previous and
  the active Home Manager generation (`nix store diff-closures`, compared
  with `sort -V`). A downgrade means an upstream revert or a bad pin, which
  is exactly the shape of the xz incident.
- Debian: pending upgrades from the security archive, from `apt-get -s` (no
  root, no network).

`audit` deliberately makes no network calls and does not scan for CVEs.
Advisory feeds are high volume and map poorly onto Nix store paths (see
Decisions), so the useful outward signal is a curated one: a human reports a
problem, and `bump`/`sync` act on it. What `audit` adds is the ability to
notice that the machine drifted, and to date an incident ("openssl moved to
3.5.1 on this generation"), before deciding to roll back.

## Home Manager changes

- Desktop entries: `xdg.dataFile."applications"` links each file from the
  profile (`recursive = true`). Verified live: garcon watches
  `~/.local/share/applications` but not the Nix profile, symlinked entries
  appear, retargeted links update the launcher immediately, and removed links
  disappear.
- Icons: garcon (`vm_tools/garcon/icon_finder.cc`) searches its
  `XDG_DATA_DIRS` and always `~/.local/share`, under `icons/{gnome,hicolor}`
  and `pixmaps`. Its `XDG_DATA_DIRS` drop-in takes effect only when garcon
  restarts, which on a fresh install comes after setup, so the profile's
  `share/icons` and `share/pixmaps` are linked into `~/.local/share` too and
  icons show at once.
- Login shell: Debian `bash` stays the login shell. The managed `~/.bashrc`
  execs the Nix `zsh` for interactive shells (with `SHELL` exported and login
  mode preserved); if zsh is missing or broken, the terminal still opens in bash.
  `CROS_NO_ZSH=1` skips the switch.
- PATH: `home.sessionPath` (absolute paths) is the one list of user
  directories. Shells get it from Home Manager; the cros-garcon drop-in (apps
  the ChromeOS launcher starts) and the `local-services` unit start PATH with
  it, followed by the Nix profile `bin`, the system (default) Nix profile
  `bin`, and each unit's system directories. The default profile bin is in
  the shared prefix, not only in the system scripts, because it is the only
  place the multi-user `nix` binary lives (`~/.nix-profile/bin` has none)
  and `/etc/zshrc`'s `nix-daemon.sh` is one-shot guarded: an interactive
  shell spawned by a GUI app (Orca, VS Code) that inherits
  `__ETC_PROFILE_NIX_SOURCED` with a reduced PATH skips the system script,
  and only the unguarded `prependSessionPath` in the shell rc files repairs
  PATH. The path is a symlink `determinate-nixd upgrade` retargets, so the
  entry stays valid across upgrades; on a machine without a system profile
  it is a harmless dead entry. Rejected alternatives: unsetting the guards
  in rc files (per-shell upkeep, duplicates the unguarded prepend, still
  cannot reach non-shell consumers like garcon apps and units), installing
  `pkgs.nix` into the Home Manager profile (a second, nixpkgs-pinned client
  next to the daemon-managed one: version skew), and wrapping one app's
  binary (the spawner rebuilds the child environment, so it cannot
  guarantee the terminal shells inside it).
  Units pick up a change when they restart (cros-garcon: next Linux restart).
- Desktop apps come from maintained sources: OpenAI's official Linux ChatGPT
  (Codex) app and the Antigravity app from llm-agents, the Antigravity IDE from
  nixpkgs. Small `wrapApp` wrappers add what Crostini needs: `NIXOS_OZONE_WL=1`
  so ChatGPT and VS Code run on Wayland (under X11 the wayland-first
  `GTK_IM_MODULE` crashes ChatGPT on first text input, and an X11 client's
  selection never reaches the ChromeOS clipboard; on Wayland sommelier-rs
  proxies the clipboard and its UTF-8 and UTF-16 types both verify),
  `CHROME_BIN` pointing Antigravity's browser agent at the installed Chromium,
  and the IDE's existing data directory `~/.antigravity-ide`. Desktop entries
  run binaries by name, so they use the wrappers.

## Memory

Memory incidents on 2026-12-05 ended in VM stops while earlyoom killed
processes that were not the cause. The cause was concurrent work with no shared
budget (agent-launched QEMU labs, the CI runner VM, unbounded Nix builds,
per-worktree Bazel servers), on a guest whose usable memory the host changes
through virtio-balloon. The plan, in phases:

0. Observe (current). `memory-recorder` writes one JSON line every 10 s to
   `~/.local/state/memory-recorder/<date>.jsonl`: memory, anon, file, shmem and
   PSI per unit cgroup under `user@<uid>.service` and in `system.slice`, global
   PSI, MemAvailable, balloon size, and the five largest process trees
   (session and cgroup) with their command lines. A file rather than the
   journal: each line is fsynced, while journald syncs ordinary messages every
   5 minutes and an abrupt VM stop loses the minutes that matter; it also keeps
   about 40 MB a day out of the shared journal quota. Finished days are gzipped
   and kept 14 days. earlyoom stays as a stopgap with only its thresholds and
   `--ignore-root-user`: no `MemoryMax` (slab from scanning `/proc` is charged
   to it, and the limit killed it six times mid-incident), no sandboxing (in a
   user unit it implies a user namespace, where root and nixbld appear as
   nobody and earlyoom looped on EPERM against Nix builds), and no
   `--prefer`/`--avoid` (comm names are truncated or renamed by Nix wrappers,
   and +300 outweighed size).
1. Cap the causes: lab parallelism and VM sizes, Nix `max-jobs`/`cores`, and
   launchers that start heavy work in `background-*.slice` scopes.
2. Isolate: `background.slice` gets `MemoryHigh`/`MemoryMax` and
   systemd-oomd `ManagedOOMMemoryPressure=kill`, so kills happen only inside
   the batch tier; earlyoom is removed. Limits come from phase 0 data.
3. Only if the interactive tier still runs out: a ranking daemon (size, recent
   growth, idleness) run log-only against recorded incidents first.

## Updates for Nix-managed apps

Nix pins Orca and the agent CLIs, so their self-updaters cannot install
anything: the staged binary would land in the read-only store. Left on, they
only produce recurring "update available" prompts, so the setup silences
them at the source rather than asking the user to dismiss each one.

- `patch-orca.py` disables Orca's background release check and the
  `orca.dev/whats-new/nudge.json` prompt in the updater chunk; both take
  effect at the next Orca start. The manual Settings → Check for updates
  path still works, which matters when a Nix bump is wanted. Each rewrite
  replaces text that must occur exactly once across the main-process
  chunks, so an Orca bump fails the build with "Re-evaluate Orca <version>
  asset compatibility" instead of silently dropping the patch. Renaming the
  chunk is fine; changing that text is not. The same script carries the
  chat outline query fix of stablyai/orca#98196 until a release has it, and
  aligns the launcher entry's
  `StartupWMClass` with the window identity Orca carries since
  stablyai/orca#64034 (1.4.307), which llm-agents' entry still misses
  (numtide/llm-agents.nix#14072).
- `home.nix` sets each agent CLI's vendor self-update switch as a session
  variable: `AGY_CLI_DISABLE_AUTO_UPDATE` (Antigravity),
  `DISABLE_AUTOUPDATER` (Claude Code) and `OPENCODE_DISABLE_AUTOUPDATE`
  (OpenCode). Codex takes the config key `check_for_update_on_startup =
  false` instead, which activation merges into `~/.codex/config.toml`.
  Orca passes the same values for launches it controls; the session
  variables extend that to manual terminals.
- The Antigravity CLI's feedback survey is a settings key, not an
  environment switch: `home.nix` activation merges `"showFeedbackSurvey":
  false` into `~/.gemini/antigravity-cli/settings.json`, which agy also
  rewrites at runtime for sign-in and workspaces.

## Orca UI CPU priority

Orca forks its chat agents from its main process, so the agents and every
build they start share Orca's cgroup (`app-orca\x2dide-<pid>.scope`); with
every core busy the UI waited behind them. Measured on 2026-12-10 with load
average 65-120 on 12 cores: the scope holding Orca's main process was stalled
on CPU 69% of the time (cgroup `cpu.pressure`, `some`).

`orca-ui-priority` (an opt-in user service) keeps Orca's UI processes in
`orcaui.scope` under `orcaui.slice` (`CPUWeight=1000`), and moves anything
else that lands there to `orca-work.scope` under `app.slice` at the default
weight, the same weight Orca's own scope has. UI processes are the
`orca-ide` binary without `ELECTRON_RUN_AS_NODE` (main, renderer, GPU,
zygotes, utilities), an allow-list, so a new kind of heavy tool needs no
configuration. Weight only orders who runs first under contention: builds
still use every idle core. The UI scope then stalled 4% of the time.

- Opt-in: `home.nix` does not install it. A user enables it in
  `~/.config/cros/host/local.nix`, pointing at the script in this flake
  (`inputs.self`):

  ```nix
  { pkgs, inputs, ... }:
  {
    systemd.user.slices.orcaui.Slice.CPUWeight = 1000;
    systemd.user.services.orca-ui-priority = {
      Unit.Description = "Give the Orca UI CPU priority over what it launches";
      Service = {
        ExecStart = "${pkgs.bun}/bin/bun run ${inputs.self}/orca-ui-priority.ts";
        Environment = "PATH=/usr/bin"; # busctl from the system's systemd
        Restart = "always";
        RestartSec = "5s";
      };
      Install.WantedBy = [ "default.target" ];
    };
  }
  ```

- It checks the UI scope every second and looks for UI processes outside it
  every 30 s (5 s while the scope is absent, so an Orca restart is picked up).
  It reads `/proc` and cgroupfs directly and runs `busctl` only to create a
  scope, so it does not spawn in the steady state. It is TypeScript run by
  Bun (`pkgs.bun`), tested with `bun test`.
- Rootless: transient scopes are created with `StartTransientUnit` (`PIDs`),
  and later moves write `cgroup.procs` inside `user@<uid>.service`, which the
  user owns. `AttachProcessesToUnit` is refused for non-delegated units.
  A scope whose processes die (OOM-kill) leaves a failed unit with no
  cgroup but a loaded name that rejects re-creation; the guard asks
  systemd for the unit's `ActiveState` (not just cgroup existence) and
  `ResetFailedUnit`s such a residue before recreating it on demand.
  Empty-process transient units are never created (systemd accepts the
  job yet leaves the unit not-found).
- Failure is safe: if it stops or misclassifies, a process keeps normal
  priority, which is the state without it. Stopping it returns the UI
  processes to normal priority.
- Not covered: `MemoryLow` for the UI has no effect while `user.slice` has
  no memory protection (needs root), and Nix daemon builds run in
  `system.slice`, outside the user manager.

## Orca hang evidence

`orca-hang-watch` (opt-in through `local.nix`) records why Orca hangs. On
2027-01-01 Orca stopped during a memory shortage, did not recover when memory
came back, and the restart destroyed the evidence. It is a diagnostic: delete
it when Orca's hangs are understood.

- A timer asks `orca-ide status` every 5 minutes (the CLI takes about 1 s of
  CPU and 200 MB for a moment). Orca's main process answers it,
  so an idle Orca passes and a hung one gives `runtime_timeout`; any other
  failure is not counted. After three timeouts a minute apart it writes a report to
  `~/.local/state/orca-hang-watch/` (JavaScript stack, threads, log ends),
  shows one ChromeOS notification and waits until Orca answers or is gone.
- It never stops or restarts Orca. It opens Node's inspector (`SIGUSR1`, local
  port 9229) only on a hung Orca, and asks Orca to close it afterwards; until
  then, or if Orca never recovers, local programs can connect to it.
- Not covered: a frozen window whose main process still answers.
- It is separate from `orca-ui-priority`, whose one-second loop must not wait
  for a hung Orca, and from `memory-recorder`, which must never spawn.
- Enable it:

  ```nix
  systemd.user.services.orca-hang-watch = {
    Unit.Description = "Record why Orca hangs, and notify";
    Service = {
      Type = "oneshot";
      ExecStart = "${pkgs.bun}/bin/bun run ${inputs.self}/orca-hang-watch.ts";
      Environment = "PATH=%h/.nix-profile/bin:/usr/bin:/bin"; # orca-ide, busctl
    };
  };
  systemd.user.timers.orca-hang-watch = {
    Unit.Description = "Check every 5 minutes that Orca answers";
    Timer = {
      OnBootSec = "2min";
      OnUnitInactiveSec = "5min"; # after a hang ends, not while it is watched
    };
    Install.WantedBy = [ "timers.target" ];
  };
  ```

## Workarounds

`workarounds.json` lists each upstream workaround with its location, reason,
and removal condition (`github-pr`/`github-issue` with repo and number, or
`manual`). `cros bump` prints their status (via `gh` when available).

## CI

GitHub Actions on pushes and pull requests touching `chromeos-dev-setup/` or
`nixpkgs/kakaotalk/`: unit tests, pure evaluation of
`homeConfigurations.ci.activationPackage.drvPath`, and `nix build .#system-deb`.
A full Home Manager build is out of scope for hosted runners. The slow
tests (whole-configuration `nix eval`,The package builds behind
`test_system_deb`, the podman container installs) run only under
`CROS_SLOW_TESTS=1`, which CI sets; the default local suite skips them so
the edit-test loop stays quick on a loaded machine.

## Decisions

| Topic | Decision | Rejected alternatives |
| --- | --- | --- |
| Platform | Google's Debian | NixOS Baguette image (community-maintained, IME/GPU unverified, harder install) |
| Structure | One pure flake, host data via input override | staging copy + `host.json` (current); wrapper user flake (two layers, repo `nixConfig` ignored); `getEnv` impurity; per-user locks |
| System arch | `x86_64-linux` fixed | host-provided system |
| Crostini detection | removed; always Crostini | eval-time `pathExists` (impure) |
| GTK paths | detected by `cros apply`, passed in host data | constants; runtime detection in shells |
| Git identity | left to the user (`~/.gitconfig`) | Nix-managed via host data; written once by `setup.bash` |
| Per-user customization | `~/.config/cros/host/local.nix` | none |
| Packages | all shared for now | split shared/personal |
| In-repo packages | relative path | GitHub URL + lock bump |
| btrfs unallocated space | balance data chunks in `clean` when under 5% of the device, to 10% | `btrfs balance start` with no filter (rewrites everything); `-musage` (metadata: the problem is unallocated space, not metadata); a timer (`clean` already runs the heavy work, and the rests keep it quiet); pausing on interrupt instead of cancelling (a paused balance blocks later runs until someone resumes or cancels it) |
| Root configuration | local Debian package | marker files; system-manager; imperative script; manifest file; systemd-confext; Ansible |
| Store deduplication | daemon-side `auto-optimise-store` in `/etc/nix/nix.custom.conf`, owned by the system package | `nix.settings` in `home.nix` (writes the client config; the daemon adds store paths, so it would not apply); NixOS-style system settings (no NixOS); relying on `cros clean` alone (the store stays unoptimised between runs) |
| Root filesystem compression | btrfs `compress=zstd:3` on `/` through an fstab entry owned by the system package, remounted immediately and again by `systemd-remount-fs` at boot | no compression (the store is the largest text/binary tree on the disk); `compress-force` (wastes CPU on already-compressed data with no space gain); a systemd remount unit (reimplements `systemd-remount-fs`); per-subvolume mounts (more units for the same filesystem-wide option); re-compressing everything with a live-root defrag (riskier than the space is worth) |
| `/dev/shm` size | 25% of RAM, remounted by a packaged unit at boot | kernel default 50% (starves the VM when ChromeOS reclaims RAM); a fixed size (wrong when RAM changes); an `/etc/fstab` entry (edits a file the package does not own, and needs its own removal code); `dev-shm.mount` options (ignored: systemd has already mounted it) |
| Login shell | bash execs zsh | `chsh` to the Nix zsh (terminal fails to open if the profile breaks) |
| Desktop entries | Home Manager links | `rm -rf` + copy (deletes unrelated entries); own manifest |
| Update flow | `bump` commits, `publish` pushes | push inside `bump` |
| Update cooldown | `bump` pins each third-party GitHub input to its newest commit at least 7 days old (never older than the locked one) | skip inputs whose newest commit is too new (daily inputs would never update); none |
| Drift detection | `audit` reads local data only: lock history (soak at pin time), generations (downgrades), apt (pending security updates) | a weekly CI `nix flake update` (nobody applies or tests the result on this machine, which is the only deployment target); CVE scanners in `audit` (`vulnix`, `grype`, `syft`, `osv-scanner`: CPE/ecosystem mapping does not describe Nix closures, so false positives drown the signal); advisory feeds (hundreds of open nixpkgs security issues, no reliable package mapping) |
| nixpkgs source | `nixpkgs.follows = "llm-agents/nixpkgs"`: one nixpkgs and numtide's cache | FlakeHub `nixpkgs-weekly` (breaks the `follows` design; soak becomes 0–7 days, averaging 3.5); a separate nixpkgs pin (cache misses for llm-agents) |
| home-manager source | flake input | `pkgs.home-manager` (CLI only, no module tree, and months behind the input) |
| nix-index-database source | flake input | nixpkgs (unavailable: it is per-revision index data, not a package); `nix-index --build` locally (hours and large memory) |
| Debian upgrades | `setup.bash` once, then `cros sync` (manual), with security and updates suites | `unattended-upgrades` (security only, or everything) |
| Memory pressure | phase 0: record per cgroup, earlyoom stopgap without name lists; later a budgeted `background.slice` with systemd-oomd (see Memory) | earlyoom name lists (`--prefer`/`--avoid`); systemd-oomd over all of `user@`/`app.slice` (one Orca scope holds every agent); `below` (aborts when run as a user: it needs root for BPF and `/proc`) |
| Orca UI CPU priority | `orca-ui-priority`, opt-in per user through `local.nix`: an allow-list keeps Orca's UI processes in a high-weight slice and moves what Orca forks back to normal weight, checked every second, rootless | wrapping the Orca launcher in a slice (agents inherit it); also wrapping each agent command (every new launch path needs a wrapper); a `Delegate=yes` service owning the cgroups (systemd kills the delegated tree on stop); `nice` or `SCHED_RESET_ON_FORK` (nice does not cross cgroups, and the renderer is forked too); netlink proc connector or eBPF for instant events (root, for no measured gain over 1 s); CPU quotas on agents (slows builds even when the UI is idle) |
| Reminders | in `cros` output only | shell start, prompt, desktop notifications |
| CI | tests + pure eval + deb build | full build; none |
| W1 trusted-users | ensured in code | note only |
| W2 GitHub rate limit | README troubleshooting (scope-less token, 0600 include) | copying the `gh` token automatically |
| Removed as dead | opencode-desktop overlay, `GSETTINGS_SCHEMA_DIR`, `~/.codex/packages/standalone` link, `CODEX_LINUX_*` variables, OpenSpec old-layout fallback, W3/W4 notes, GSSAPI cleanup, root-shell repair, `nixpkgs/orca-deb-bin`, `nixpkgs/orca-ide`, commented legacy blocks | |
| Kept | `sommelier-x@1` `SOMMELIER_SCALE=1.0` (Debian sets 0.5), adb rule, vim removal, `remoteMobileControl.enable` (Desktop owns remote control) | |
