CalVer cut of Graphban (`YYYY.MM.N`). `/health` reports this as `version`; `git_sha` is the exact build (`63def6126`).

**Highlights**
* fleet 0.18.78rc24 released (#4180)
* Feature: #4183 GRPH-3254: read sequence diagrams in foldable sections with a Show path filter
* Feature: #4185 GRPH-3262: the type tag must fit the drawing to link a system spec as a spec
* Feature: #4189 GRPH-3250: edit a diagram on the canvas — add, rename, connect, remove, group, move; locked surfaces refuse
* Feature: #4198 GRPH-3310: one test per GRPH-3243 size case so aggregate runtime cannot trip the 5s timeout
* Feature: #4203 GRPH-3251: a remove keeps every other box's group; a move into a group that already names it keeps its label
* Feature: #4211 GRPH-3269: Merge commit '90e3476c0de9eaff32124ee2b283750307551799' into gb/watch-prd-approved-shared-ef4a71665dd1c9af38c4b437fb3d0087-39
* Feature: #4218 GRPH-3270: accept-as-built requires a Rules section; a correction from the live version supersedes at the next major
* Feature: #4215 GRPH-3255 (from gb/watch-prd-approved-shared-cb4fed74d072aae938c4b437fb3d0087-1)

**Since 2026.12.89**
- #4183 [feature] GRPH-3254: read sequence diagrams in foldable sections with a Show path filter
- #4188 GRPH-3300 (from gb/line-df01d4d7ea3e155dd2044afddf31afce-62)
- #4185 [feature] GRPH-3262: the type tag must fit the drawing to link a system spec as a spec
- #4191 GRPH-3299: put_document refuses a missing body on a draft save and a body sent with unlink
- #4190 GRPH-3298 (from gb/line-df01d4d7ea3e155dd2044afddf31afce-61)
- #4189 [feature] GRPH-3250: edit a diagram on the canvas — add, rename, connect, remove, group, move; locked surfaces refuse
- #4192 GRPH-3301: diagram parser speed tests assert load-independent work, not wall-clock
- #4196 GRPH-3306: Mermaid diagrams draw in the dark theme; print re-inks them for white paper
- #4198 [feature] GRPH-3310: one test per GRPH-3243 size case so aggregate runtime cannot trip the 5s timeout
- #4197 GRPH-3307 (from gb/line-df01d4d7ea3e155dd2044afddf31afce-57)
- #4193 GRPH-3303 (from gb/line-df01d4d7ea3e155dd2044afddf31afce-48)
- #4201 GRPH-3311: the back-edge and approved-diagram walks get explicit real-wait budgets, not the implicit 5s default
- #4194 GRPH-3305 (from gb/line-df01d4d7ea3e155dd2044afddf31afce-54)
- #4195 GRPH-3304 (from gb/line-df01d4d7ea3e155dd2044afddf31afce-50)
- #4199 GRPH-3308: following a flow dims connections no step uses, not only those with an outside box
- #4200 GRPH-3302 (from gb/line-df01d4d7ea3e155dd2044afddf31afce-58)
- #4180 [fleet 0.18.78rc24] Beta cut: graphban-fleet 0.18.78rc24 (RELEASED_WITH 2026.12.89)
- #4203 [feature] GRPH-3251: a remove keeps every other box's group; a move into a group that already names it keeps its label
- #4204 GRPH-3315: deadline tests prove the ordering, not a sub-second wall-clock budget
- #4205 GRPH-3316: recovery skips a locked worktree instead of committing a person's edits on every pass
- #4206 GRPH-3318: an unreadable process environment demotes only that process, not the whole sweep
- #4207 GRPH-3317: releasing.md says a downgrade commits a running child's work once, then removes its folder
- #4209 GRPH-3314: the current step's number goes on the connection in the step's direction, not the reverse one
- #4210 GRPH-3319: corrupt-roster recovery skips locked worktrees before salvage commits
- #4202 GRPH-3313: per-job pnpm dest and a per-runner store outside it; concurrent setups no longer delete each other
- #4213 GRPH-3322: exclude the last_used stamp from two query-count tests; exercise the throttle boundary
- #4212 GRPH-3321: the query-count test counts out the key's throttled last_used stamp and exercises the >60s gap between calls
- #4214 GRPH-3323 (from gb/line-df01d4d7ea3e155dd2044afddf31afce-69)
- #4211 [feature] GRPH-3269: Merge commit '90e3476c0de9eaff32124ee2b283750307551799' into gb/watch-prd-approved-shared-ef4a71665dd1c9af38c4b437fb3d0087-39
- #4216 GRPH-3326 (from gb/line-df01d4d7ea3e155dd2044afddf31afce-65)
- #4218 [feature] GRPH-3270: accept-as-built requires a Rules section; a correction from the live version supersedes at the next major
- #4208 GRPH-3309: lesson extraction resolves like chat — the project's credential, not the deployment default
- #4219 GRPH-3330: measure get_flow growth in serving calls, not elapsed time
- #4215 [feature] GRPH-3255 (from gb/watch-prd-approved-shared-cb4fed74d072aae938c4b437fb3d0087-1)
- #4222 GRPH-3331: _update_branch fetches the PR base with an explicit destination refspec — a non-default base in a single-branch clone is read at the remote's tip
- #4220 GRPH-3329: resume a branch in a single-branch clone; say why a fetch failed
- #4223 GRPH-3325: park a PRD item blocked on a person wait outside the PRD
- #4217 GRPH-3320: Offline, chosen under the new semantics, outranks every model pointer
- #4224 GRPH-3335: reset the agent_calls sweep counter per test — the shared process counter put one DELETE inside a random measured call
- #4221 GRPH-3333: wait for the rerun's own attempt instead of calling the old attempt red again
- #4228 GRPH-3334: accept-as-built requires a diagram that can be a spec; a correction naming the live base is stored while a PRD holds the draft

**Known gaps**
- A note dragged on a board saved as an idea is not kept after a reload.
- A project set to Offline uses no chat model, but still uses decider models if the deployment has one set.
- If a project's model times out during lesson extraction, the extraction fails instead of moving to the default.

**Artifact**
`graphban-2026.12.90.tar.gz` is backend + Alembic, prebuilt `web/dist`, `GIT_SHA`, no `.env`. GitHub's source zip is not this tree.

**Apply**
Compose: Settings → This box → Updates → Install.
Native: unpack and `graphban_host.py upgrade --release ./graphban-2026.12.90 --sha 63def6126`.

**Verify**
```
curl -s https://<host>/health
# version 2026.12.90, git_sha 63def6126, db ok
```

