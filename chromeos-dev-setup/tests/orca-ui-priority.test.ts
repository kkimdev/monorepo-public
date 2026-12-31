// Check orca-ui-priority against a fake /proc and cgroup tree.
// Run: bun test ./chromeos-dev-setup/tests/orca-ui-priority.test.ts

import { afterEach, beforeEach, expect, test } from "bun:test";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, relative } from "node:path";
import * as prio from "../orca-ui-priority.ts";

const UID = 1000;
const USER = `user.slice/user-${UID}.slice/user@${UID}.service`;
const ORCA = "/nix/store/x-orca-1.0/lib/Orca/orca-ide";
const UI_ENV = "HOME=/home/u\0PATH=/bin\0";
const NODE_ENV = "HOME=/home/u\0ELECTRON_RUN_AS_NODE=1\0";
const APP_SCOPE = `${USER}/app.slice/app-orca-1.scope`;
const UI = `${USER}/orcaui.slice/orcaui.scope`;

let tmp: string;
let busctlCalls: string[][];
let scopeStates: Record<string, "active" | "failed" | "absent">;
let resetCalls: string[];
let guard: prio.Guard;
const saved = { ...prio.io };

function cgroup(rel: string, pids: number[] = []): string {
  const d = join(prio.paths.cgroup, rel);
  mkdirSync(d, { recursive: true });
  writeFileSync(join(d, "cgroup.procs"), pids.map((p) => `${p}\n`).join(""));
  return d;
}

function processAt(pid: number, exe: string, env: string, rel: string): void {
  const d = join(prio.paths.proc, String(pid));
  mkdirSync(d, { recursive: true });
  symlinkSync(exe, join(d, "exe"));
  writeFileSync(join(d, "environ"), env);
  writeFileSync(join(d, "cgroup"), `0::/${rel}\n`);
  cgroup(rel, [...prio.procs(join(prio.paths.cgroup, rel)), pid]);
}

/** What the kernel does: leave the old cgroup, join the new one. */
function fakeAttach(cgdir: string, pid: number): void {
  const old = prio.cgroupOf(pid)!;
  writeFileSync(join(old, "cgroup.procs"), prio.procs(old).filter((p) => p !== pid).map((p) => `${p}\n`).join(""));
  writeFileSync(join(cgdir, "cgroup.procs"), [...prio.procs(cgdir), pid].map((p) => `${p}\n`).join(""));
  writeFileSync(join(prio.paths.proc, String(pid), "cgroup"), `0::/${relative(prio.paths.cgroup, cgdir)}\n`);
}

/** StartTransientUnit: create the scope's cgroup and move the PIDs. */
function fakeBusctl(args: string[]) {
  busctlCalls.push(args);
  const [scope, slice, count] = [args[6], args[14], Number(args[17])];
  const target = cgroup(`${USER}/${slice}/${scope}`);
  for (const pid of args.slice(18, 18 + count).map(Number)) fakeAttach(target, pid);
  return { ok: true, stdout: "", stderr: "" };
}

const members = (dir: string) => prio.procs(dir).sort((a, b) => a - b);
const unit = (call: string[]) => [call[6], call[14]];

beforeEach(() => {
  tmp = mkdtempSync(join(tmpdir(), "orca-ui-priority-"));
  prio.paths.proc = join(tmp, "proc");
  prio.paths.cgroup = join(tmp, "cgroup");
  busctlCalls = [];
  resetCalls = [];
  scopeStates = {};
  Object.assign(prio.io, {
    attach: fakeAttach,
    busctl: fakeBusctl,
    log: () => {},
    scopeState: (scope: string) => scopeStates[scope] ?? "absent",
    resetFailed: (scope: string) => {
      resetCalls.push(scope);
      scopeStates[scope] = "absent";
      return true;
    },
  });
  guard = new prio.Guard(join(prio.paths.cgroup, USER));
});

afterEach(() => {
  Object.assign(prio.io, saved);
  rmSync(tmp, { recursive: true, force: true });
});

test("isUi accepts orca-ide and rejects Node helpers, other binaries and gone pids", () => {
  processAt(10, ORCA, UI_ENV, APP_SCOPE);
  processAt(11, ORCA, NODE_ENV, APP_SCOPE);
  processAt(12, ORCA, "ELECTRON_RUN_AS_NODE=1\0", APP_SCOPE);
  processAt(13, "/nix/store/y-claude/bin/claude", UI_ENV, APP_SCOPE);
  expect(prio.isUi(10)).toBe(true);
  expect(prio.isUi(11)).toBe(false);
  expect(prio.isUi(12)).toBe(false);
  expect(prio.isUi(13)).toBe(false);
  expect(prio.isUi(99)).toBeNull();
});

test("managerRoot finds user@UID.service and refuses anything else", () => {
  const self = join(prio.paths.proc, "self");
  mkdirSync(self, { recursive: true });
  writeFileSync(join(self, "cgroup"), `0::/${USER}/app.slice/orca-ui-priority.service\n`);
  expect(prio.managerRoot(UID)).toBe(guard.root);
  writeFileSync(join(self, "cgroup"), "0::/system.slice/x.service\n");
  expect(() => prio.managerRoot(UID)).toThrow();
});

test("find creates the UI scope with only UI processes under the manager", () => {
  processAt(10, ORCA, UI_ENV, APP_SCOPE); // main
  processAt(11, ORCA, UI_ENV, `${USER}/app.slice/cros-garcon.service`); // renderer
  processAt(12, ORCA, NODE_ENV, APP_SCOPE); // Node helper
  processAt(13, "/bin/claude", UI_ENV, APP_SCOPE); // agent
  processAt(14, ORCA, UI_ENV, "system.slice/other.service"); // outside the manager
  expect(guard.find()).toBe(prio.FIND_IDLE_MS);
  expect(members(guard.uiDir)).toEqual([10, 11]);
  expect(busctlCalls.map(unit)).toEqual([["orcaui.scope", "orcaui.slice"]]);
  expect(members(join(prio.paths.cgroup, APP_SCOPE))).toEqual([12, 13]);
});

test("find without Orca retries soon and creates nothing", () => {
  processAt(13, "/bin/claude", UI_ENV, APP_SCOPE);
  expect(guard.find()).toBe(prio.FIND_EMPTY_MS);
  expect(busctlCalls).toEqual([]);
});

test("find adds to an existing UI scope without busctl", () => {
  cgroup(UI);
  processAt(10, ORCA, UI_ENV, UI);
  processAt(11, ORCA, UI_ENV, APP_SCOPE);
  guard.find();
  expect(members(guard.uiDir)).toEqual([10, 11]);
  expect(busctlCalls).toEqual([]);
});

test("evict moves what Orca forks to the work scope", () => {
  processAt(10, ORCA, UI_ENV, UI);
  processAt(20, "/bin/claude", UI_ENV, UI); // agent forked by main
  processAt(21, ORCA, NODE_ENV, UI); // Node helper forked by main
  guard.evict(); // creates orca-work.scope
  expect(members(guard.uiDir)).toEqual([10]);
  expect(members(guard.workDir)).toEqual([20, 21]);
  expect(busctlCalls.map(unit)).toEqual([["orca-work.scope", "app.slice"]]);
  processAt(22, "/bin/rustc", UI_ENV, UI); // later: existing scope, no busctl
  guard.evict();
  expect(members(guard.workDir)).toEqual([20, 21, 22]);
  expect(busctlCalls.length).toBe(1);
});

test("release returns the UI to normal priority", () => {
  processAt(10, ORCA, UI_ENV, UI);
  processAt(11, ORCA, UI_ENV, UI);
  cgroup(`${USER}/app.slice/orca-work.scope`);
  guard.release();
  expect(members(guard.uiDir)).toEqual([]);
  expect(members(guard.workDir)).toEqual([10, 11]);
});

test("a gone or foreign pid does not stop a move", () => {
  cgroup(`${USER}/app.slice/orca-work.scope`);
  processAt(20, "/bin/claude", UI_ENV, UI);
  prio.io.attach = (cgdir, pid) => {
    if (pid === 99) throw new Error("ESRCH");
    fakeAttach(cgdir, pid);
  };
  expect(guard.move([99, 20], guard.workDir, prio.WORK_SCOPE, prio.WORK_SLICE)).toBe(1);
  expect(members(guard.workDir)).toEqual([20]);
});

test("a failed UI scope residue is reset on search, recreated on demand", () => {
  // orcaui.scope's processes were OOM-killed: systemd removed the cgroup
  // (uiDir absent) but kept the failed unit loaded, so re-creation alone
  // would fail forever. find() clears the residue; the next UI process
  // recreates the scope live (no empty-scope creation).
  scopeStates[prio.UI_SCOPE] = "failed";
  expect(guard.find()).toBe(prio.FIND_EMPTY_MS);
  expect(resetCalls).toEqual([prio.UI_SCOPE]);
  expect(busctlCalls).toEqual([]);
  processAt(10, ORCA, UI_ENV, APP_SCOPE);
  guard.find();
  expect(members(guard.uiDir)).toEqual([10]);
});

test("a failed scope does not wedge move: reset, then recreate with pids", () => {
  scopeStates[prio.UI_SCOPE] = "failed";
  processAt(10, ORCA, UI_ENV, APP_SCOPE);
  guard.find();
  expect(resetCalls).toEqual([prio.UI_SCOPE]);
  expect(members(guard.uiDir)).toEqual([10]);
});

test("an active scope whose cgroup is not ready yet is not recreated", () => {
  // StartTransientUnit queues the job; cgroup appears a tick later.
  scopeStates[prio.UI_SCOPE] = "active";
  processAt(10, ORCA, UI_ENV, APP_SCOPE);
  guard.find();
  expect(busctlCalls).toEqual([]);
  expect(members(guard.uiDir)).toEqual([]);
});

// The fakes above replace scopeState, so only this test notices a D-Bus call
// that systemd does not have.
// It needs to run under the user's systemd, which alone may move processes there.
const underUserManager = readFileSync("/proc/self/cgroup", "utf8").includes(`/user@${process.getuid!()}.service/`);
test.skipIf(!underUserManager)("a failed scope is seen and recreated in the real systemd", async () => {
  Object.assign(prio.io, { ...saved, log: () => {} });
  Object.assign(prio.paths, { proc: "/proc", cgroup: "/sys/fs/cgroup" });
  const scope = `orca-ui-priority-test-${process.pid}.scope`;
  const real = new prio.Guard(prio.managerRoot(process.getuid!()));
  const dir = join(real.root, prio.WORK_SLICE, scope);
  const until = async (check: () => boolean) => {
    for (let i = 0; i < 50 && !check(); i++) await Bun.sleep(100);
    expect(check()).toBe(true);
  };
  const doomed = Bun.spawn(["sleep", "60"]);
  const child = Bun.spawn(["sleep", "60"]);
  try {
    expect(prio.io.scopeState(scope)).toBe("absent");
    // Outliving RuntimeMaxSec fails the unit and removes its cgroup.
    expect(saved.busctl([
      "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
      "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))", scope, "fail", "3",
      "Slice", "s", prio.WORK_SLICE, "PIDs", "au", "1", String(doomed.pid), "RuntimeMaxUSec", "t", "100000", "0",
    ]).ok).toBe(true);
    await until(() => prio.io.scopeState(scope) === "failed");
    await until(() => real.move([child.pid], dir, scope, prio.WORK_SLICE) === 1);
    expect(prio.io.scopeState(scope)).toBe("active");
    expect(prio.cgroupOf(child.pid)).toBe(dir);
  } finally {
    doomed.kill();
    child.kill();
    await child.exited;
    prio.io.resetFailed(scope);
  }
}, 20_000);

test("cgroupOf reads the live cgroup v2 /proc format", () => {
  prio.paths.proc = "/proc";
  prio.paths.cgroup = "/sys/fs/cgroup";
  expect(prio.cgroupOf("self")).toStartWith("/sys/fs/cgroup/");
  expect(prio.procs("/nonexistent")).toEqual([]);
});
