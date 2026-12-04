/**
 * Where the floating docs trigger sits, in px from the viewport's bottom-right (GRPH-2138). The
 * app shell reserves `DOCS_TRIGGER_CLEARANCE` at the bottom of its scroll container so the last
 * row, a zoom bar or an action's shortcut hint can always be scrolled clear of the button.
 * Its own module so shell tests that stub the reader still get the geometry.
 */
export const DOCS_TRIGGER = { inset: 24, size: 50 } as const;
export const DOCS_TRIGGER_CLEARANCE = DOCS_TRIGGER.inset + DOCS_TRIGGER.size + 8;
