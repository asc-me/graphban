# GRPH-3650 — Settings → Machines, as built

Each shot is the real `MachinesPanel` with the app's CSS against a stubbed `/api`
(harness: `web/e2e/layout/?view=machines`). Laptop is open: four installed states and one
folded not-installed row. Desk is the other tab.

To regenerate, run `pnpm exec playwright test e2e/machines-layout.play.ts --project layout`
from `web/`. The test asserts column alignment at 1216 px and fit at 390 px, then writes
the PNGs here.

| Width | As built |
|---|---|
| 1216 px | ![1216](panel-1216.png) |
| 390 px | ![390](panel-390.png) |
