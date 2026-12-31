// Run: bun test ./chromeos-dev-setup/tests/orca-hang-watch.test.ts

import { expect, test } from "bun:test";
import { handlesSigusr1, parseStat, parseStatus } from "../orca-hang-watch.ts";

test("only a runtime timeout counts as a hang", () => {
  // Replies of Orca 1.4.320: running, stopped with SIGSTOP, not running.
  expect(parseStatus('{"ok":true,"result":{"app":{"running":true},"runtime":{"state":"ready","reachable":true}}}')).toBe("answers");
  expect(parseStatus('{"ok":false,"error":{"code":"runtime_timeout","message":"Timed out"}}')).toBe("hung");
  expect(parseStatus('{"ok":true,"result":{"app":{"running":false},"runtime":{"state":"not_running","reachable":false}}}')).toBe("other");
  expect(parseStatus('{"ok":false,"error":{"code":"something_else"}}')).toBe("other");
  expect(parseStatus("")).toBe("other"); // the CLI was killed or crashed
});

test("parseStat reads past a name with spaces and parentheses", () => {
  const stat = "42 (a) b (c) R 1 2 3 0 -1 4 5 6 7 8 100 23 9 9 20 0";
  expect(parseStat(stat)).toEqual({ name: "a) b (c", state: "R", ticks: 123 });
});

test("SIGUSR1 is sent only to a process that catches it", () => {
  expect(handlesSigusr1("Name:\torca-ide\nSigCgt:\t00000001418146ff\n")).toBe(true);
  expect(handlesSigusr1("SigCgt:\t0000000000000000\n")).toBe(false);
  expect(handlesSigusr1("")).toBe(false);
});
