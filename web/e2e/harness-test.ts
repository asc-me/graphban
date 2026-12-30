import { test as base } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { BENCH_ORIGIN, LAYOUT_ORIGIN } from "./ports";

/** Both e2e Vite servers: the layout harness and the canvas bench page (GRPH-3034). */
const ORIGINS = [LAYOUT_ORIGIN, BENCH_ORIGIN];

/**
 * GRPH-3379. `route.fetch` uses Node's `http.Agent({ keepAlive: true })`. Vite's server
 * destroys an idle keep-alive socket after `keepAliveTimeout` (5s). The first page holds
 * dependency optimization longer than that, then the next module reuses the dead socket
 * and the read is `read ECONNRESET`. The browser then reports `net::ERR_FAILED` because
 * the route is aborted, and the landmark never appears. `connection: close` makes this
 * request the last on its socket. Still one attempt — not a retry and not a longer wait.
 */
export function fetchHeaders(original: Record<string, string>): Record<string, string> {
  const headers: Record<string, string> = {};
  for (const [name, value] of Object.entries(original)) {
    if (name.toLowerCase() !== "connection") headers[name] = value;
  }
  headers.connection = "close";
  return headers;
}

/**
 * GRPH-3033. `test` for every `.play.ts` file. Its `page` differs in two ways.
 *
 * 1. Requests to the e2e servers go through Node (`route.fetch`), not Chrome's network
 *    stack. Chrome on Linux aborts every request in flight with `net::ERR_NETWORK_CHANGED`
 *    when the host gains or loses a network interface, loopback requests included, and
 *    starting a container does that. The first page on each worker holds its module requests
 *    open for seconds while Vite optimizes dependencies, so one container started on the
 *    host blanked all of them for good; the next page loads in under a second and passed.
 *    Each request is still made once: a request that fails here fails in the page.
 *    The fetch must not reuse a keep-alive socket. Node destroys an idle one after 5s
 *    (`keepAliveTimeout`); a module read after that is `read ECONNRESET` and the page stays
 *    blank (GRPH-3379). `fetchHeaders` sets `connection: close` so there is no socket to reuse.
 *    The bench page has no dependencies to optimize, so its window is short, and it is
 *    loaded the same way. Its timings start after the load and make no requests.
 * 2. When a test fails, it prints what the browser reported. A blank page used to fail with
 *    only "element(s) not found".
 */
export const test = base.extend({
  page: async ({ page }, use, testInfo) => {
    const problems: string[] = [];
    page.on("console", (msg) => {
      if (msg.type() === "error") problems.push(`console.error: ${msg.text()}`);
    });
    page.on("pageerror", (err) => problems.push(`page error: ${err.stack ?? err.message}`));
    page.on("requestfailed", (req) =>
      problems.push(`request failed: ${req.method()} ${req.url()} ${req.failure()?.errorText ?? ""}`),
    );
    page.on("response", (res) => {
      if (res.status() >= 400) {
        problems.push(`HTTP ${res.status()} ${res.statusText()}: ${res.request().method()} ${res.url()}`);
      }
    });
    // Asked for and never answered: a request the server holds is neither failed nor an error.
    const pending = new Set<string>();
    page.on("request", (req) => pending.add(req.url()));
    page.on("requestfinished", (req) => pending.delete(req.url()));
    page.on("requestfailed", (req) => pending.delete(req.url()));

    for (const origin of ORIGINS) {
      await page.route(`${origin}/**`, async (route) => {
        // The server holds a dependency request until its first optimize ends, so this waits
        // as long as the landmark does. route.fetch's own default is 30s.
        const response = await route
          .fetch({
            timeout: COMPILE.timeout,
            headers: fetchHeaders(route.request().headers()),
          })
          .catch((err: Error) => {
            if (!page.isClosed()) problems.push(`fetch failed: ${route.request().url()} ${err.message}`);
          });
        if (response) await route.fulfill({ response });
        else await route.abort();
      });

      // Vite's reload channel is answered here and stays silent. Chrome refuses the real
      // socket from a page served this way, and no test wants a reload in the middle of it.
      await page.routeWebSocket(`${origin.replace("http", "ws")}/**`, () => {});
    }

    await use(page);

    // A request still being answered when the test ends is not a failure of the test.
    await page.unrouteAll({ behavior: "ignoreErrors" });

    if (testInfo.status === testInfo.expectedStatus) return;
    const lines = [...problems, ...[...pending].map((url) => `request never finished: ${url}`)];
    // stdout, not an attachment: the list reporter cuts an attachment's text at 300 characters.
    console.log(
      `[harness page] ${testInfo.titlePath.join(" › ")}\n` +
        (lines.length
          ? // Every line indented: gbfleet reads the block up to the first that is not (GRPH-3380).
            lines.map((line) => `  ${line.replace(/\n/g, "\n    ")}`).join("\n")
          : "  no console errors, failed requests or unanswered requests"),
    );
  },
});
