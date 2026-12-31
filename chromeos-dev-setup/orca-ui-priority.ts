/**
 * orca-ui-priority: give the Orca UI CPU priority over what Orca launches.
 *
 * Orca's chat agents are forked by its main process, so they and every build
 * they run share Orca's cgroup; under a full CPU the UI waits behind them.
 * This service keeps Orca's UI processes (the `orca-ide` binary - main,
 * renderer, GPU, zygotes, utilities - minus its Node helpers, which run with
 * ELECTRON_RUN_AS_NODE) in orcaui.scope under orcaui.slice, whose CPUWeight
 * home.nix sets. Anything else that lands there (agents, their builds, Node
 * helpers) moves to orca-work.scope under app.slice, which has the default
 * weight, as Orca's own scope does. Nothing outside Orca's processes is
 * touched.
 *
 * It never spawns in the steady state: it reads /proc and cgroupfs directly
 * and runs busctl only to create a scope. Every second it checks the UI
 * scope; it looks for UI processes outside it every 30 s, or every 5 s while
 * the scope is absent (Orca not running or restarted). On stop, the UI
 * processes move to orca-work.scope, i.e. back to normal priority.
 *
 * A scope's cgroup is created by systemd asynchronously (StartTransientUnit
 * only queues the job), so "no cgroup directory" is not the same as "no
 * live unit": a failed residue (e.g. orcaui.scope after its processes were
 * OOM-killed, when systemd removes the cgroup but keeps the failed unit
 * loaded) also has no directory, and re-creating it would fail forever
 * against the residue. `scopeState` therefore asks systemd itself, and
 * `ensureScope` clears a failed residue (ResetFailed) before recreating
 * it when a process actually needs the scope (or `repairFailed` clears it
 * proactively on each search tick). Finally, an empty-process
 * StartTransientUnit is never used: with no PIDs systemd would accept the
 * job yet leave the unit not-found, which wedged both scopes in a
 * recorded failure (2026-12-25), so empty scopes are simply not created —
 * `move()` only creates a scope while holding processes to move into it.
 */

import { existsSync, readdirSync, readFileSync, readlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";

export const paths = { proc: "/proc", cgroup: "/sys/fs/cgroup" };

const ORCA_EXE_SUFFIX = "/lib/Orca/orca-ide";
const NODE_MARKER = "\0ELECTRON_RUN_AS_NODE=";

export const UI_SLICE = "orcaui.slice";
export const UI_SCOPE = "orcaui.scope";
export const WORK_SLICE = "app.slice";
export const WORK_SCOPE = "orca-work.scope";
export const TICK_MS = 1000;
export const FIND_IDLE_MS = 30_000;
export const FIND_EMPTY_MS = 5_000;

/** Side effects, replaceable in tests. */
export const io = {
  log(msg: string): void {
    console.log(msg);
  },
  /** Move one process into cgdir (the kernel moves all its threads). */
  attach(cgdir: string, pid: number): void {
    writeFileSync(join(cgdir, "cgroup.procs"), String(pid));
  },
  busctl(args: string[]): { ok: boolean; stdout: string; stderr: string } {
    // A stuck D-Bus call must not wedge the guard loop.
    const r = Bun.spawnSync(["busctl", "--user", ...args], { stdout: "pipe", stderr: "pipe", timeout: 10_000 });
    return { ok: r.exitCode === 0, stdout: r.stdout.toString().trim(), stderr: r.stderr.toString().trim() };
  },
  /**
   * A scope's state from systemd's own record: "failed" (a residue to reset),
   * "absent" (free to create) or "active" (live, or between states: wait).
   */
  scopeState(scope: string): "active" | "failed" | "absent" {
    const unit = io.busctl([
      "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
      "org.freedesktop.systemd1.Manager", "GetUnit", "s", scope,
    ]);
    const path = unit.stdout.match(/^o "([^"]+)"$/)?.[1];
    if (!path) return "absent"; // not loaded
    const state = io.busctl([
      "get-property", "org.freedesktop.systemd1", path,
      "org.freedesktop.systemd1.Unit", "ActiveState",
    ]).stdout.match(/^s "([^"]+)"$/)?.[1];
    if (state === "failed") return "failed";
    return state === undefined || state === "inactive" ? "absent" : "active";
  },
  /** Clear a failed unit so its name can be re-created. */
  resetFailed(scope: string): boolean {
    const r = io.busctl([
      "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
      "org.freedesktop.systemd1.Manager", "ResetFailedUnit", "s", scope,
    ]);
    if (!r.ok) io.log(`resetting failed ${scope} failed: ${r.stderr}`);
    return r.ok;
  },
};

/** Absolute cgroupfs directory of pid ("self" works), or null if it is gone. */
export function cgroupOf(pid: number | "self"): string | null {
  let text: string;
  try {
    text = readFileSync(join(paths.proc, String(pid), "cgroup"), "utf8");
  } catch {
    return null;
  }
  const line = text.split("\n").find((l) => l.startsWith("0::"));
  return line ? join(paths.cgroup, line.slice(3)) : null;
}

/** cgroupfs directory of this user's systemd manager (user@UID.service). */
export function managerRoot(uid: number): string {
  const path = cgroupOf("self") ?? "";
  const marker = `/user@${uid}.service`;
  const end = path.indexOf(marker + "/");
  const at = end >= 0 ? end : path.endsWith(marker) ? path.length - marker.length : -1;
  if (at < 0) throw new Error(`not running under user@${uid}.service: ${path}`);
  return path.slice(0, at + marker.length);
}

/** true for Orca's own Electron process, false otherwise, null if gone. */
export function isUi(pid: number): boolean | null {
  try {
    if (!readlinkSync(join(paths.proc, String(pid), "exe")).endsWith(ORCA_EXE_SUFFIX)) return false;
    const environ = readFileSync(join(paths.proc, String(pid), "environ"), "latin1");
    return !("\0" + environ).includes(NODE_MARKER);
  } catch {
    return null;
  }
}

export function procs(cgdir: string): number[] {
  try {
    return readFileSync(join(cgdir, "cgroup.procs"), "utf8").split("\n").filter(Boolean).map(Number);
  } catch {
    return [];
  }
}

/** Create a transient scope holding pids (systemd moves them). */
function startScope(scope: string, slice: string, pids: number[]): boolean {
  const r = io.busctl([
    "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
    "org.freedesktop.systemd1.Manager", "StartTransientUnit",
    "ssa(sv)a(sa(sv))", scope, "fail", "3",
    "Description", "s", `orca-ui-priority: ${scope}`,
    "Slice", "s", slice,
    "PIDs", "au", String(pids.length), ...pids.map(String), "0",
  ]);
  if (!r.ok) io.log(`creating ${scope} failed: ${r.stderr}`);
  return r.ok;
}

/**
 * Ensure scope exists as a live unit; return true when its cgroup directory
 * is ready to attach to. A failed residue is reset first (its name would
 * otherwise reject re-creation forever). Creation is queued
 * asynchronously, so a just-created scope reports false this tick and the
 * next one sees the directory. An empty live scope needs no PIDs.
 */
function ensureScope(scope: string, slice: string, dir: string, pids: number[]): boolean {
  if (existsSync(dir)) return true;
  const state = io.scopeState(scope);
  if (state === "failed") {
    io.resetFailed(scope);
    return startScope(scope, slice, pids);
  }
  if (state === "active") return false; // cgroup not created yet
  return startScope(scope, slice, pids);
}

export class Guard {
  readonly uiDir: string;
  readonly workDir: string;

  constructor(readonly root: string) {
    this.uiDir = join(root, UI_SLICE, UI_SCOPE);
    this.workDir = join(root, WORK_SLICE, WORK_SCOPE);
  }

  /** Move pids into cgdir, creating its scope when absent; count moved. */
  move(pids: number[], cgdir: string, scope: string, slice: string): number {
    if (pids.length === 0) return 0;
    if (!ensureScope(scope, slice, cgdir, pids)) {
      // systemd creates the cgroup asynchronously; the next tick sees it.
      return 0;
    }
    let moved = 0;
    for (const pid of pids) {
      try {
        io.attach(cgdir, pid);
        moved++;
      } catch {
        // exited, or not ours to move
      }
    }
    return moved;
  }

  /** UI processes under this user's manager but not in the UI scope. */
  uiOutside(): number[] {
    const inside = new Set(procs(this.uiDir));
    const found: number[] = [];
    let names: string[];
    try {
      names = readdirSync(paths.proc);
    } catch {
      return [];
    }
    for (const name of names) {
      if (!/^\d+$/.test(name)) continue;
      const pid = Number(name);
      if (inside.has(pid) || !isUi(pid)) continue;
      if (cgroupOf(pid)?.startsWith(this.root + "/")) found.push(pid);
    }
    return found;
  }

  /** Bring UI processes in; returns ms until the next search. */
  find(): number {
    const n = this.move(this.uiOutside(), this.uiDir, UI_SCOPE, UI_SLICE);
    if (n) io.log(`prioritized ${n} Orca UI processes`);
    // Lazily recreated when a process actually needs them: creating an
    // empty scope eagerly would fight Orca being absent, and a failed
    // residue is cleared by ensureScope at that moment anyway.
    this.repairFailed();
    return existsSync(this.uiDir) ? FIND_IDLE_MS : FIND_EMPTY_MS;
  }

  /** Clear failed scope residues so the next move recreates them live. */
  repairFailed(): void {
    for (const [scope, dir] of [[UI_SCOPE, this.uiDir], [WORK_SCOPE, this.workDir]] as const) {
      if (!existsSync(dir) && io.scopeState(scope) === "failed") io.resetFailed(scope);
    }
  }

  evict(): void {
    const others = procs(this.uiDir).filter((p) => isUi(p) === false);
    const n = this.move(others, this.workDir, WORK_SCOPE, WORK_SLICE);
    if (n) io.log(`moved ${n} non-UI processes to normal priority`);
  }

  release(): void {
    const n = this.move(procs(this.uiDir), this.workDir, WORK_SCOPE, WORK_SLICE);
    io.log(`stopping: returned ${n} UI processes to normal priority`);
  }
}

async function main(): Promise<void> {
  const guard = new Guard(managerRoot(process.getuid!()));
  for (const sig of ["SIGTERM", "SIGINT"] as const) {
    process.on(sig, () => {
      guard.release();
      process.exit(0);
    });
  }
  io.log(`watching ${guard.uiDir}; others go to ${guard.workDir}`);
  let nextFind = 0;
  for (;;) {
    if (performance.now() >= nextFind) nextFind = performance.now() + guard.find();
    guard.evict();
    await Bun.sleep(TICK_MS);
  }
}

if (import.meta.main) await main();
