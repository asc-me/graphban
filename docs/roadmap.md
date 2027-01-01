# Roadmap

A phased roadmap with progress rolled up from milestones, plus a **shareable read-only
public link**.

## Phases

Milestones are grouped into three phases with fixed metadata:

| Phase | Window | Color |
| --- | --- | --- |
| **MVP** | 2–4 weeks | `#c6f24e` |
| **Post-MVP** | Q3 2026 | `#7ca2ff` |
| **Later** | exploring | `#a78bfa` |

The page shows PRDs in lanes (Now, Next, Later, Shipped), placed from PRD state. A Milestones
band shows the milestone phases when any exist, each with a title, a tag, and a done state.

## Public roadmap

- The Roadmap view has a **Copy public link** button that copies `…/embed/roadmap`.
- `/embed/roadmap` is an unauthenticated, read-only page (its own branded header) backed by
  `GET /api/public/roadmap`.
- The in-app view and the public page share one `RoadmapBoard` component.

## How it works

- Data: the `milestones` table (added by Alembic migration `0003`), seeded from the design.
- Service: `backend/app/services/roadmap.py` — `list_roadmap` groups milestones by phase and
  computes progress.
- Frontend: `web/src/features/roadmap/` (`RoadmapView`, `EmbedRoadmapPage`, `RoadmapBoard`).

## API

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/roadmap` | JWT | Phases with milestones + progress |
| GET | `/api/public/roadmap` | **public** | Same, read-only, for the share link |

## Delivery on each card (GRPH-3492)

A PRD card shows `N tasks, D done, R released, latest in <release>`, from the releases
recorded with the release call. Open the card to list its merged pull requests with their type
and the release each went out in, or "merged, not released"; a task whose merge commit is not
known says so, and so does one that merged before the first recorded release was published:
it is in no recorded range, so its release is not known, never "merged, not released". Record
the earlier releases with `python3 scripts/graphban_release.py record-earlier`. A project with no recorded release shows merged pull requests with their type
and says nothing about releases — no release count, and no "merged, not released". The counts
and lists come in the board's one reply. Shipped still depends only on closing the PRD.

The public and embedded replies show the counts and the release names. They send
`pull_requests: []` unless the server knows the repository is public, so task titles do not
leave the server. An empty list is counts only: the card is not presented as something to
open. When the repository is known public, a task with `severity: security` stays off that
list until a recorded release contains it. Each pull request is decided from the repository
in its own URL. Visibility is recorded per repository in `projects.repo_visibility` (and
`projects.repo_public` for the primary), GitHub's own answer to an unauthenticated
`GET /repos/{owner}/{name}` (`services/repo_visibility`). A background pass asks again
after five hours; an answer older than six hours is unknown, so a repository that turns
private stops showing links and a still-public one keeps them while the next pass runs.
The public GET only reads that record and does not write. A private repository, one never checked, a
failed check, a stale answer, a missing pull request URL and a non-GitHub host all leave
it unknown, and unknown sends nothing for that pull request, title included. Changing the
project's repositories drops answers for repositories it no longer owns.
