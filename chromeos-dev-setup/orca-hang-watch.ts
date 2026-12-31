/**
 * orca-hang-watch: when Orca stops answering, record why and tell the user.
 *
 * A diagnostic, meant to be deleted once Orca's hangs are understood: on
 * 2027-01-01 Orca hung for hours, and restarting it destroyed the evidence.
 *
 * A timer starts it every 5 minutes. `orca-ide status` answers from Orca's main
 * process, so it tells a hung Orca from an idle one. After CHECKS timeouts,
 * RETRY_MS apart, it writes a report, shows one ChromeOS notification, and stays until
 * Orca answers again or is gone, so one hang gives one report. It never stops
 * or restarts Orca.
 *
 * The report (~/.local/state/orca-hang-watch/<time>.txt) holds what a restart
 * destroys: the JavaScript stack of the main process, what each of its threads
 * waits for and how much CPU it uses, and the end of Orca's logs. Memory over
 * time is in memory-recorder's files.
 *
 * The stack comes from Node's inspector, which SIGUSR1 opens on a local port
 * and which is closed again afterwards. It works while JavaScript runs, not
 * while the main thread is blocked in native code; the thread list covers that.
 */

import { appendFileSync, mkdirSync, readdirSync, readFileSync, readlinkSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

const CHECKS = 3;
const RETRY_MS = Number(process.env.ORCA_HANG_WATCH_RETRY_MS ?? 60_000);
const CLI_TIMEOUT_MS = 30_000;
const INSPECTOR = "127.0.0.1:9229";
const INSPECTOR_TIMEOUT_MS = 10_000;
const CPU_SAMPLE_MS = 3000;
const LOG_TAIL_BYTES = 8192;

const DATA = process.env.ORCA_USER_DATA_PATH ?? join(homedir(), ".config/orca");
const REPORTS = join(process.env.XDG_STATE_HOME ?? join(homedir(), ".local/state"), "orca-hang-watch");
const NOTIFICATIOND = "/opt/google/cros-containers/bin/notificationd";

/** "other": Orca is not running, or the CLI itself failed; not evidence of a hang. */
export type Status = "answers" | "hung" | "other";

export function parseStatus(stdout: string): Status {
  try {
    const reply = JSON.parse(stdout);
    if (reply.error?.code === "runtime_timeout") return "hung";
    return reply.ok && reply.result.runtime.reachable ? "answers" : "other";
  } catch {
    return "other";
  }
}

function status(): Status {
  const cli = Bun.spawnSync(["orca-ide", "status", "--json"], { stderr: "ignore", timeout: CLI_TIMEOUT_MS });
  return parseStatus(cli.stdout.toString());
}

function read(path: string): string {
  try {
    return readFileSync(path, "utf8").trim();
  } catch (e) {
    return `(${(e as Error).message})`;
  }
}

/** Orca's main process, or null when its PID file is stale. */
function orcaPid(): number | null {
  try {
    const { pid } = JSON.parse(readFileSync(join(DATA, "orca-runtime.json"), "utf8"));
    return readlinkSync(`/proc/${pid}/exe`).endsWith("/orca-ide") ? pid : null;
  } catch {
    return null;
  }
}

/** Fields of /proc/<pid>/stat; the command name before them may hold spaces. */
export function parseStat(stat: string): { name: string; state: string; ticks: number } {
  const end = stat.lastIndexOf(")");
  const fields = stat.slice(end + 2).split(" ");
  return { name: stat.slice(stat.indexOf("(") + 1, end), state: fields[0], ticks: Number(fields[11]) + Number(fields[12]) };
}

async function threads(pid: number): Promise<string> {
  const dir = `/proc/${pid}/task`;
  const sample = () => new Map(readdirSync(dir).map((tid) => [tid, parseStat(read(`${dir}/${tid}/stat`))]));
  const before = sample();
  await Bun.sleep(CPU_SAMPLE_MS);
  const rows = [...sample()].map(([tid, t]) => {
    const ticks = t.ticks - (before.get(tid)?.ticks ?? t.ticks); // 100 a second
    return `${tid}\t${t.state}\t${Math.round((ticks * 1000) / CPU_SAMPLE_MS)}%\t${read(`${dir}/${tid}/wchan`)}\t${t.name}`;
  });
  return ["thread\tstate\tCPU\twaits in\tname", ...rows].join("\n");
}

/** Node opens the inspector on SIGUSR1; a process without a handler would die of it. */
export function handlesSigusr1(procStatus: string): boolean {
  const caught = procStatus.match(/^SigCgt:\s*([0-9a-f]+)$/m)?.[1];
  return caught !== undefined && ((BigInt(`0x${caught}`) >> 9n) & 1n) === 1n;
}

async function inspectorUrl(): Promise<string | null> {
  try {
    const reply = await fetch(`http://${INSPECTOR}/json/list`, { signal: AbortSignal.timeout(1000) });
    return ((await reply.json()) as { webSocketDebuggerUrl: string }[])[0].webSocketDebuggerUrl;
  } catch {
    return null;
  }
}

async function jsStack(pid: number): Promise<string> {
  if (!handlesSigusr1(read(`/proc/${pid}/status`))) return "(Orca does not handle SIGUSR1)";
  if (await inspectorUrl()) return `(${INSPECTOR} already belongs to another debugger)`;
  process.kill(pid, "SIGUSR1");
  let url: string | null = null;
  for (let i = 0; i < 10 && !(url = await inspectorUrl()); i++) await Bun.sleep(300);
  if (!url) return "(the inspector did not open)";

  const socket = new WebSocket(url);
  const send = (id: number, method: string, params = {}) => socket.send(JSON.stringify({ id, method, params }));
  try {
    return await new Promise<string>((resolve) => {
      setTimeout(() => resolve("(no answer: the main thread is not running JavaScript)"), INSPECTOR_TIMEOUT_MS);
      socket.onerror = () => resolve("(the inspector connection failed)");
      socket.onopen = () => {
        send(1, "Debugger.enable");
        send(2, "Debugger.pause");
      };
      socket.onmessage = (message) => {
        const event = JSON.parse(String(message.data));
        if (event.method !== "Debugger.paused") return;
        resolve(
          event.params.callFrames
            .map((f: any) => `${f.functionName || "(anonymous)"} ${f.url}:${f.location.lineNumber + 1}:${f.location.columnNumber + 1}`)
            .join("\n"),
        );
      };
    });
  } finally {
    if (socket.readyState === WebSocket.OPEN) {
      // Queued when the main thread is blocked: Orca runs them if it recovers.
      send(3, "Debugger.disable");
      send(4, "Runtime.evaluate", { expression: "setTimeout(() => process._debugEnd(), 1000)" });
      await Bun.sleep(300);
      socket.close();
    }
  }
}

async function tail(path: string): Promise<string> {
  try {
    return (await Bun.file(path).slice(-LOG_TAIL_BYTES).text()).trim();
  } catch (e) {
    return `(${(e as Error).message})`;
  }
}

async function writeReport(pid: number): Promise<string> {
  mkdirSync(REPORTS, { recursive: true, mode: 0o700 });
  const now = new Date();
  const local = new Date(now.getTime() - now.getTimezoneOffset() * 60_000).toISOString().slice(0, 19);
  const path = join(REPORTS, `${local.replaceAll(":", "")}.txt`);
  writeFileSync(path, `Orca (pid ${pid}) did not answer ${CHECKS} times in a row; ${local}\n`, { mode: 0o600 });
  // One section at a time, so a later failure keeps the earlier ones.
  const sections: [string, () => Promise<string> | string][] = [
    ["Threads of the main process", () => threads(pid)],
    ["JavaScript stack of the main process", () => jsStack(pid)],
    ["Memory pressure", () => read("/proc/pressure/memory")],
    ["End of daemon.log", () => tail(join(DATA, "logs/daemon.log"))],
    ["End of main.trace.ndjson", () => tail(join(DATA, "logs/main.trace.ndjson"))],
  ];
  for (const [title, collect] of sections) {
    const text = await Promise.resolve().then(collect).catch((e: Error) => `(${e.message})`);
    appendFileSync(path, `\n== ${title}\n${text}\n`);
  }
  return path;
}

/** ChromeOS notification. Crostini ships the daemon but nothing starts it. */
async function notify(summary: string, body: string): Promise<void> {
  const daemon = Bun.spawn([NOTIFICATIOND, "--display_name=wayland-0", "--virtwl_device=/dev/wl0"], {
    stdout: "ignore",
    stderr: "ignore",
  });
  try {
    await Bun.sleep(1000);
    const call = Bun.spawnSync([
      "busctl", "--user", "call", "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
      "org.freedesktop.Notifications", "Notify", "susssasa{sv}i",
      "Orca", "0", "", summary, body, "0", "0", "0",
    ], { timeout: 5000 });
    if (call.exitCode !== 0) console.log(`notification failed: ${call.stderr.toString().trim()}`);
    await Bun.sleep(1000);
  } finally {
    daemon.kill();
  }
}

async function main(): Promise<void> {
  for (let i = 0; i < CHECKS; i++) {
    if (i) await Bun.sleep(RETRY_MS);
    if (status() !== "hung") return;
  }
  const pid = orcaPid();
  if (pid === null) return;
  const path = await writeReport(pid);
  console.log(`Orca (pid ${pid}) hangs; report: ${path}`);
  await notify("Orca is not responding", `Report saved: ${path}`).catch((e: Error) => console.log(`notification failed: ${e.message}`));

  let now: Status = "hung";
  while (orcaPid() === pid && now !== "answers") {
    await Bun.sleep(RETRY_MS);
    now = status();
  }
  const end = `Orca ${now === "answers" ? "answers again" : "is gone"}; ${new Date().toString()}`;
  console.log(end);
  appendFileSync(path, `\n== End\n${end}\n`);
}

if (import.meta.main) {
  await main();
  process.exit(0);
}
