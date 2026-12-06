/**
 * Ports and start commands for the Playwright web servers (GRPH-2179).
 *
 * The self-hosted CI runners (ubuntu-srv-ci-1/2/3) share one host, so a fixed port
 * collides with a concurrent frontend job or a server a killed job left behind
 * ("http://127.0.0.1:5199 is already used"). CI picks a free port per job and passes
 * it in BENCH_PORT / LAYOUT_PORT; locally the defaults below apply.
 *
 * The commands run vite through `node` from the local install, never `pnpm exec`:
 * playwright spawns `config.webServer.command` in `/bin/sh`, whose PATH on the runners
 * does not carry pnpm (`/bin/sh: 1: pnpm: not found`, exit 127).
 */
export const DEFAULT_BENCH_PORT = 5199;
export const DEFAULT_LAYOUT_PORT = 5198;

export function portFrom(raw: string | undefined, fallback: number, name: string): number {
  if (raw === undefined || raw === "") return fallback;
  const port = Number(raw);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error(`${name}=${JSON.stringify(raw)} is not a TCP port`);
  }
  return port;
}

export const BENCH_PORT = portFrom(process.env.BENCH_PORT, DEFAULT_BENCH_PORT, "BENCH_PORT");
export const LAYOUT_PORT = portFrom(process.env.LAYOUT_PORT, DEFAULT_LAYOUT_PORT, "LAYOUT_PORT");

export const BENCH_ORIGIN = `http://127.0.0.1:${BENCH_PORT}`;
export const LAYOUT_ORIGIN = `http://127.0.0.1:${LAYOUT_PORT}`;

/** `node <vite bin>` for one e2e vite config; relative to `web/`, playwright's cwd. */
export function viteCommand(config: string, port: number): string {
  return `node node_modules/vite/bin/vite.js --config ${config} --host 127.0.0.1 --port ${port} --strictPort`;
}
