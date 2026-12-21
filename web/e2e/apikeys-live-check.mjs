// Throwaway GRPH-2696 live check — real browser, real CSS. Deleted after use.
import { chromium } from "@playwright/test";

const browser = await chromium.launch({
  executablePath: "/home/alex/.cache/ms-playwright/chromium-1228/chrome-linux64/chrome",
});
const page = await browser.newPage({ viewport: { width: 1200, height: 1000 } });
await page.goto("http://127.0.0.1:5197/e2e/apikeys-live/", { waitUntil: "networkidle" });
await page.getByRole("tab", { name: /Keys/ }).click();
await page.getByText("p delegation").waitFor();

const report = await page.evaluate(() => {
  const trunc = (el) => el.scrollWidth > el.clientWidth + 1;
  return [...document.querySelectorAll('[data-line="first"]')].map((first) => {
    const card = first.parentElement;
    const cardRight = card.getBoundingClientRect().right;
    const code = first.querySelector("code");
    const spans = [...first.querySelectorAll(":scope > span")];
    const used = spans.find((s) => /^(used |never used)/.test(s.textContent));
    const overflow = [...first.children]
      .filter((el) => el.getBoundingClientRect().right > cardRight + 1)
      .map((el) => el.textContent);
    return {
      name: spans[0].textContent,
      prefix: code.textContent,
      prefixTruncated: trunc(code),
      used: used ? used.textContent : null,
      usedTruncated: used ? trunc(used) : null,
      firstLineButtons: first.querySelectorAll("button").length,
      revokeControls: [...card.querySelectorAll("button")]
        .filter((b) => /^Revoke/.test(b.textContent)).map((b) => b.textContent),
      overflowPastCard: overflow,
      panelWidth: card.getBoundingClientRect().width,
    };
  });
});
console.log(JSON.stringify(report, null, 2));

// The single Revoke on the gban-setup row must open the revoke-and-rerun dialog.
const setupCard = page.getByText("p delegation").locator("xpath=ancestor::div[contains(@class,'rounded-[11px]')][1]");
await setupCard.getByRole("button", { name: "Revoke", exact: true }).click();
const dialogTitle = await page.getByRole("dialog").getAttribute("aria-label");
console.log("DIALOG:", dialogTitle);
await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();

await page.screenshot({ path: "/tmp/grph-2696-keys.png", fullPage: true });
await browser.close();

const bad = report.filter((r) => r.prefixTruncated || r.usedTruncated || r.firstLineButtons > 0 || r.overflowPastCard.length > 0);
const setup = report.find((r) => r.name === "p delegation");
const ok = bad.length === 0 && setup.revokeControls.length === 1 && /then run gban setup/.test(dialogTitle ?? "");
console.log(ok ? "LIVE CHECK PASS" : "LIVE CHECK FAIL");
process.exit(ok ? 0 : 1);
