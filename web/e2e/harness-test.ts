import { test as base } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3033. `test` for the layout harness files. Its `page` differs in two ways.
 *
 * 1. Requests to the harness server go through Node (`route.fetch`), not Chrome's network
 *    stack. Chrome on Linux aborts every request in flight with `net::ERR_NETWORK_CHANGED`
 *    when the host gains or loses a network interface, loopback requests included, and
 *    starting a container does that. The first page on each worker holds its module requests
 *    open for seconds while Vite optimizes dependencies, so one container started on the
 *    host blanked all of them for good; the next page loads in under a second and passed.
 *    Each request is still made once: a request that fails here fails in the page.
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

    await page.route(`${LAYOUT_ORIGIN}/**`, async (route) => {
      // The server holds a dependency request until its first optimize ends, so this waits as
      // long as the landmark does. route.fetch's own default is 30s.
      const response = await route.fetch({ timeout: COMPILE.timeout }).catch((err: Error) => {
        if (!page.isClosed()) problems.push(`fetch failed: ${route.request().url()} ${err.message}`);
      });
      if (response) await route.fulfill({ response });
      else await route.abort();
    });

    // Vite's reload channel is answered here and stays silent. Chrome refuses the real socket
    // from a page served this way, and no test wants a reload in the middle of it.
    await page.routeWebSocket(`${LAYOUT_ORIGIN.replace("http", "ws")}/**`, () => {});

    await use(page);

    // A request still being answered when the test ends is not a failure of the test.
    await page.unrouteAll({ behavior: "ignoreErrors" });

    if (testInfo.status === testInfo.expectedStatus) return;
    const lines = [...problems, ...[...pending].map((url) => `request never finished: ${url}`)];
    // stdout, not an attachment: the list reporter cuts an attachment's text at 300 characters.
    console.log(
      `[harness page] ${testInfo.titlePath.join(" › ")}\n` +
        (lines.length
          ? lines.map((line) => `  ${line}`).join("\n")
          : "  no console errors, failed requests or unanswered requests"),
    );
  },
});
