import { execFileSync } from "node:child_process";
import { readdirSync, rmSync, statSync } from "node:fs";
import { join } from "node:path";

/**
 * Ports and start commands for the Playwright web servers (GRPH-2179, GRPH-3541).
 *
 * Every run gets its own two ports and starts its own two servers. The ports used to be fixed
 * at 5199/5198 with `reuseExistingServer` on locally, so on a host with several worktrees a
 * second `pnpm bench` adopted the first one's servers, serving the other tree's source. When
 * the first run ended it killed them under the second: `read ECONNRESET`, then
 * `ECONNREFUSED`, and whichever tests were loading failed as a missing element.
 *
 * BENCH_PORT / LAYOUT_PORT still pin a port (CI sets them). A port left unset is taken free
 * from the kernel and written back to the environment: playwright loads this file again in
 * each worker process, which inherits the environment and so agrees with the servers.
 *
 * The commands run vite through `node` from the local install, never `pnpm exec`:
 * playwright spawns `config.webServer.command` in `/bin/sh`, whose PATH on the runners
 * does not carry pnpm (`/bin/sh: 1: pnpm: not found`, exit 127).
 */
export function portFrom(raw: string, name: string): number {
  const port = Number(raw);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error(`${name}=${JSON.stringify(raw)} is not a TCP port`);
  }
  return port;
}

/** `count` distinct free ports. A child process, because the config has to load synchronously. */
function freePorts(count: number): string[] {
  const script = `
    const net = require("node:net");
    const take = () => new Promise((ok) => {
      const s = net.createServer().listen(0, "127.0.0.1", () => ok(s));
    });
    Promise.all(Array.from({ length: ${count} }, take)).then((all) => {
      console.log(all.map((s) => s.address().port).join(" "));
      all.forEach((s) => s.close());
    });`;
  return execFileSync(process.execPath, ["-e", script], { encoding: "utf8" }).trim().split(" ");
}

const unset = ["BENCH_PORT", "LAYOUT_PORT"].filter((name) => !process.env[name]);
if (unset.length > 0) {
  const free = freePorts(unset.length);
  unset.forEach((name, i) => (process.env[name] = free[i]));
}

export const BENCH_PORT = portFrom(process.env.BENCH_PORT!, "BENCH_PORT");
export const LAYOUT_PORT = portFrom(process.env.LAYOUT_PORT!, "LAYOUT_PORT");

export const BENCH_ORIGIN = `http://127.0.0.1:${BENCH_PORT}`;
export const LAYOUT_ORIGIN = `http://127.0.0.1:${LAYOUT_PORT}`;

/**
 * Vite dependency cache for one e2e server, relative to `web/`. The port is part of the name
 * because two checkouts can link the same `node_modules`, and concurrent runs take different
 * ports: with one shared path, a run re-optimizes `deps` under the other, whose pages then get
 * 504 (GRPH-3543).
 */
export function depsCacheDir(server: "bench" | "layout", port: number): string {
  return `node_modules/.vite-e2e/${server}-${port}`;
}

/**
 * A run takes fresh ports, so every run leaves a cache behind (about 26 MB). Remove the ones
 * older than a day; a younger one may belong to a run that is still going.
 */
export function pruneDepsCaches(root: string, now: number = Date.now()): void {
  let names: string[];
  try {
    names = readdirSync(root);
  } catch {
    return; // no e2e server has run on this install yet
  }
  for (const name of names) {
    if (!/^(bench|layout)-\d+$/.test(name)) continue;
    const dir = join(root, name);
    // Another server starting now may remove the same directory first.
    const stat = statSync(dir, { throwIfNoEntry: false });
    if (stat && now - stat.mtimeMs > 24 * 60 * 60 * 1000) rmSync(dir, { recursive: true, force: true });
  }
}

/** `node <vite bin>` for one e2e vite config; relative to `web/`, playwright's cwd. */
export function viteCommand(config: string, port: number): string {
  return `node node_modules/vite/bin/vite.js --config ${config} --host 127.0.0.1 --port ${port} --strictPort`;
}
