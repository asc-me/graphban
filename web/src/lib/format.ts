/**
 * The one way the app prints a count (GRPH-2139). Thousands are grouped with a comma and
 * nothing else — no locale-dependent separator, no stray space — so "52,113" reads the
 * same in the switcher, the sidebar, the Fleet header and the Activity header.
 *
 * The locale is pinned to en-US rather than the browser's: a count shown beside the same
 * count elsewhere must not change shape with the reader's settings.
 */
const COUNT = new Intl.NumberFormat("en-US", { useGrouping: true });

export function formatCount(n: number): string {
  return COUNT.format(n);
}
