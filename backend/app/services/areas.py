"""A project's area list, and a task's suggested area (GRPH-3486).

An area is a part of the code (`code`) or a named subject that crosses folders (`subject`),
each with its own path list. A task holds at most one. The area is suggested from the task's
touchpoints; a person or planner can choose or clear it, and that choice is never overwritten.
"""
from __future__ import annotations

import fnmatch
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import Validation
from app.models import Item, Project, ProjectArea

KINDS = ("code", "subject")

#: Graphban's own starting list. Seeded by migration 0357 onto the Graphban project.
GRAPHBAN_STARTER: list[dict] = [
    # The fleet's backend files sit under `backend/`, so they get "server": listing them here
    # would tie with it, and a tie suggests nothing.
    {"name": "fleet", "kind": "code", "paths": ["fleet/"]},
    {"name": "server", "kind": "code", "paths": ["backend/"]},
    {"name": "web", "kind": "code", "paths": ["web/"]},
    {"name": "CLI", "kind": "code", "paths": ["cli/"]},
    {"name": "release and CI", "kind": "code", "paths": [".github/", "scripts/", "start.sh"]},
    {"name": "docs", "kind": "code", "paths": ["docs/", "README.md", "AGENTS.md"]},
    {"name": "auth", "kind": "subject", "paths": ["backend/app/security/", "backend/app/*auth*.py",
                                                    "backend/tests/*auth*.py"]},
    {"name": "memory", "kind": "subject", "paths": ["backend/app/*memory*.py", "backend/tests/*memory*.py"]},
    {"name": "review", "kind": "subject", "paths": ["backend/app/*review*.py", "backend/tests/*review*.py"]},
]


def list_areas(db: Session, project_id: str) -> list[ProjectArea]:
    return list(db.scalars(select(ProjectArea).where(ProjectArea.project_id == project_id)
                           .order_by(ProjectArea.position, ProjectArea.name)))


def view(area: ProjectArea) -> dict:
    return {"name": area.name, "kind": area.kind, "paths": list(area.paths or [])}


def _clean(raw: list[dict]) -> list[dict]:
    out, seen = [], set()
    for entry in raw or []:
        name = str(entry.get("name") or "").strip()
        kind = entry.get("kind") or "code"
        if not name:
            raise Validation("an area needs a name")
        if kind not in KINDS:
            raise Validation(f"area {name!r}: kind must be one of {', '.join(KINDS)}")
        if name.lower() in seen:
            raise Validation(f"area {name!r} is listed twice")
        seen.add(name.lower())
        paths = [str(p).strip() for p in (entry.get("paths") or []) if str(p).strip()]
        out.append({"name": name, "kind": kind, "paths": paths})
    return out


def replace_areas(db: Session, project_id: str, raw: list[dict]) -> list[ProjectArea]:
    """Make the project's list exactly `raw`. Tasks keep an area that is no longer listed."""
    cleaned = _clean(raw)
    for row in list_areas(db, project_id):
        db.delete(row)
    db.flush()
    for i, entry in enumerate(cleaned):
        db.add(ProjectArea(id=uuid.uuid4().hex, project_id=project_id, position=i, **entry))
    db.flush()
    return list_areas(db, project_id)


def _matches(touchpoint: str, path: str) -> bool:
    t = touchpoint.strip().lstrip("./")
    p = path.strip().lstrip("./")
    if not t or not p:
        return False
    if any(c in p for c in "*?["):
        return fnmatch.fnmatchcase(t, p)
    if p.endswith("/"):
        return t.startswith(p)
    return t == p or t.startswith(p + "/")


def suggest(areas: list[ProjectArea], touchpoints) -> str | None:
    """The area these touchpoints point at, or None. A subject wins over a part of the code;
    a tie among the best-scoring areas of the deciding kind gives None, never a guess."""
    # `path::symbol` is the file `path`; a file counts once however many symbols name it.
    tps = list(dict.fromkeys(t.split("::", 1)[0] for t in (touchpoints or [])
                             if isinstance(t, str)))
    scores: dict[str, tuple[str, int]] = {}
    for area in areas:
        n = sum(1 for t in tps if any(_matches(t, p) for p in (area.paths or [])))
        if n:
            scores[area.name] = (area.kind, n)
    for kind in ("subject", "code"):
        of_kind = {k: n for k, (kd, n) in scores.items() if kd == kind}
        if of_kind:
            best = max(of_kind.values())
            top = [k for k, n in of_kind.items() if n == best]
            return top[0] if len(top) == 1 else None
    return None


def refresh_item(db: Session, item: Item) -> None:
    """Suggest the item's area from its touchpoints. Does nothing for a chosen area or a
    project with no area list."""
    if item.area_chosen:
        return
    areas = list_areas(db, item.project_id)
    if item.area and item.area not in {a.name for a in areas}:
        return  # the area was removed from the list: tasks keep it
    if areas:
        item.area = suggest(areas, item.touchpoints)


def choose(db: Session, item: Item, name: str | None) -> None:
    """A person's or planner's choice: a listed area name, or empty/None to clear."""
    name = (name or "").strip()
    if name:
        listed = {a.name: a.name for a in list_areas(db, item.project_id)}
        if name not in listed:
            raise ValueError(f"unknown area {name!r}; this project's areas: "
                             f"{', '.join(sorted(listed)) or 'none'}")
    item.area = name or None
    item.area_chosen = True


def seed_graphban(db: Session, project: Project) -> None:
    if not list_areas(db, project.id):
        replace_areas(db, project.id, GRAPHBAN_STARTER)
