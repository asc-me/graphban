# GRPH-3649 — Linked projects panel, as built

Each shot is the real `ProjectLinksPanel` with the app's CSS, opened against a stubbed `/api`
(harness: `web/e2e/layout/?view=project-links`). Outgoing and incoming groups are both present,
a waiting request shows Accept and Decline, and one removed link stays folded.

To regenerate these, run `pnpm exec playwright test e2e/project-links-layout.play.ts --project layout`
from `web/`. The test measures the layout, then writes the PNGs here.

| Width | As built | What the width asserts |
|---|---|---|
| 1000 px | ![panel at 1000px](panel-1000.png) | The "what a link allows" box is three columns. A row's Remove stays to the right of the project name. The page does not scroll sideways. |
| 390 px | ![panel at 390px](panel-390.png) | The three columns stack. A row's Remove goes under the project name. The page does not scroll sideways. |
