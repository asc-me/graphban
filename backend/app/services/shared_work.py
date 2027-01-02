"""Open work that touches both projects of a link (GRPH-3669).

`find` lists it, each entry with the reason it is there. The number of queries is fixed
(projects, open tickets, open PRDs, dependencies, joined PRDs), whatever the number of
tickets: the matching is done on the rows read once.

Counts as shared work, while the ticket or PRD is open and neither project is archived:
- a ticket waiting on a ticket in the other project;
- a ticket or PRD opened through the link;
- a PRD joined across the link;
- a ticket or PRD whose text names the other project by tag or name, or one of its ticket
  or PRD ids. Whole words only: a tag inside another word does not count.
"""
# area: core
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from app import tagging
from app.models import Item, Link, Prd, PrdLink, Project, ProjectLink


def _word(text: str, flags: int = 0) -> re.Pattern:
    return re.compile(rf"(?<!\w){re.escape(text)}(?!\w)", flags)


class _Side:
    def __init__(self, project: Project):
        self.id = project.id
        self.tag = project.tag
        self.name = (project.name or "").strip()
        self.tag_re = _word(self.tag) if self.tag else None
        self.name_re = _word(self.name, re.IGNORECASE) if self.name else None
        self.id_re = (re.compile(rf"(?<!\w){re.escape(self.tag)}-[A-Z]?\d+(?!\w)")
                      if self.tag else None)

    def named_in(self, text: str) -> str | None:
        """Why `text` names this project, or None."""
        if self.id_re is not None:
            found = self.id_re.search(text)
            if found:
                return f"names {found.group(0)} of {self.tag}"
        if self.tag_re is not None and self.tag_re.search(text):
            return f"names the tag {self.tag}"
        if self.name_re is not None and self.name_re.search(text):
            return f"names the project {self.name}"
        return None


def find(db: Session, link: ProjectLink) -> list[dict]:
    """The open work touching both projects of `link`: {kind, ref, project_id, reason}."""
    ids = [link.from_project_id, link.to_project_id]
    projects = {p.id: p for p in db.scalars(select(Project).where(Project.id.in_(ids)))}
    if len(projects) != 2 or any(p.archived_at is not None for p in projects.values()):
        return []
    sides = {pid: _Side(p) for pid, p in projects.items()}
    other = {ids[0]: ids[1], ids[1]: ids[0]}
    found: dict[tuple[str, str], dict] = {}

    def add(kind: str, project_id: str, ref: str, reason: str) -> None:
        entry = found.setdefault((kind, ref), {
            "kind": kind, "ref": ref, "project_id": project_id, "reasons": []})
        if reason not in entry["reasons"]:
            entry["reasons"].append(reason)

    items = db.execute(select(
        Item.id, Item.project_id, Item.number, Item.title, Item.description,
        Item.filed_from_project_id,
    ).where(Item.project_id.in_(ids), Item.status != "done")).all()
    open_items = {}
    for it in items:
        ref = tagging.render(sides[it.project_id].tag, "item", it.number)
        open_items[it.id] = (it.project_id, ref)
        if it.filed_from_project_id == other[it.project_id]:
            add("ticket", it.project_id, ref, "opened through the link")
        why = sides[other[it.project_id]].named_in(f"{it.title}\n{it.description or ''}")
        if why:
            add("ticket", it.project_id, ref, why)

    prds = db.execute(select(
        Prd.id, Prd.project_id, Prd.number, Prd.title, Prd.body, Prd.filed_from_project_id,
    ).where(Prd.project_id.in_(ids), Prd.close_record.is_(None))).all()
    open_prds = {}
    for p in prds:
        ref = tagging.render(sides[p.project_id].tag, "prd", p.number)
        open_prds[(p.id, p.project_id)] = ref
        if p.filed_from_project_id == other[p.project_id]:
            add("prd", p.project_id, ref, "opened through the link")
        why = sides[other[p.project_id]].named_in(f"{p.title}\n{p.body or ''}")
        if why:
            add("prd", p.project_id, ref, why)

    waiting, blocker = aliased(Item), aliased(Item)
    deps = db.execute(
        select(waiting.id, blocker.id)
        .select_from(Link)
        .join(waiting, waiting.id == Link.a)
        .join(blocker, blocker.id == Link.b)
        .where(Link.type == "dependency", waiting.project_id.in_(ids),
               blocker.project_id.in_(ids), waiting.project_id != blocker.project_id)
    ).all()
    for w_id, b_id in deps:
        if w_id in open_items and b_id in open_items:
            project_id, ref = open_items[w_id]
            add("ticket", project_id, ref, f"waits on {open_items[b_id][1]} in the other project")

    joins = db.execute(select(
        PrdLink.prd_a_id, PrdLink.project_a_id, PrdLink.prd_b_id, PrdLink.project_b_id,
    ).where(PrdLink.status == "accepted", PrdLink.project_a_id.in_(ids),
            PrdLink.project_b_id.in_(ids), PrdLink.project_a_id != PrdLink.project_b_id)).all()
    for a_id, a_pid, b_id, b_pid in joins:
        a_ref, b_ref = open_prds.get((a_id, a_pid)), open_prds.get((b_id, b_pid))
        if a_ref and b_ref:
            add("prd", a_pid, a_ref, f"joined to {b_ref}")
            add("prd", b_pid, b_ref, f"joined to {a_ref}")

    out = []
    for entry in found.values():
        reasons = entry.pop("reasons")
        out.append({**entry, "reason": "; ".join(reasons)})
    return sorted(out, key=lambda e: (e["kind"], e["ref"]))
