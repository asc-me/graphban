"""Sync payload for one project (GRPH-P89 S2, D2).

``entity`` builds the S0 record ``{type, id, version, hash, body}``. ``body`` is
only the keys in ``BODY_ALLOW``. A new column on the model stays off the wire
until someone adds it here. ``hash`` is ``sha256:`` of that body's canonical
JSON (sorted keys, no extra whitespace), so the same content hashes the same.

Actors are a display label. The link stores no org member list, so an email
is never a label. API keys, enrolment codes, seat ids, embeddings, transcripts
and box settings are not fields of any allow-list, so they are not read.
"""
# area: cloud
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from types import SimpleNamespace
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Event, Item, Prd, Project, Request, RequestComment, SyncManifest, SyncOutbox, User,
)
from app import tagging
from app.services.project_sync_outbox import version_in_range, wire_version
from app.services import items as items_svc
from app.services import prds as prds_svc
from app.services import waits as waits_svc
from app.services.project_sync_client import ENTITY_TYPES

# Top-level body keys, per entity type. The test pins this tuple. ``title`` is
# the item read's name; the rest are the fields the item names that
# ``item_dict`` does not itself render (description, acceptance, blocker,
# links, status history) plus the item_dict fields that are the work rather
# than who holds it. ``assignee``, ``claimed_by`` and ``built_by`` stay off:
# dumping ``item_dict`` as-is would put the box user and the seat on the wire.
ITEM_KEYS = (
    "title", "description", "acceptance", "evidence", "blocker", "links",
    "tags", "touchpoints", "status", "kind", "prd_id", "line_id", "status_history",
)
PRD_KEYS = (
    "body", "sections", "grill_state", "baseline_hash", "version", "coverage",
)
#: GBC-P23 holder fields (GRPH-1978). Not in ``ITEM_KEYS``: they go out only while the
#: project's effective level is ``full`` and the console has stored it (``holders_on``), and
#: only when there is a holder to name. ``assignee`` is ``{id, name}`` from the assignable
#: people list; ``held_by`` is ``{kind, label, owner?, agent_kind?}``. Never an email, an
#: agent or seat id, a claim token or an enrolment code.
HOLDER_KEYS = ("assignee", "held_by", "asked_by")
#: ``model`` and ``harness`` (GRPH-3441) are the agent's declared ones, sent only behind the
#: ``triage_facts`` gate and only when declared: never the vendor, never an empty value.
HELD_BY_KEYS = ("kind", "label", "owner", "agent_kind", "model", "harness")

# Comments have no answer and waits do. Both types carry the same four keys
# so a new column on either model is still an edit to this tuple.
NOTE_KEYS = ("text", "answer", "timestamps", "actor")

BODY_ALLOW: dict[str, tuple[str, ...]] = {
    "item": ITEM_KEYS,
    "prd": PRD_KEYS,
    "comment": NOTE_KEYS,
    "wait": NOTE_KEYS,
}

# The rollup only. ``coverage()`` also returns per-item drift and titles;
# those are not the summary, and copying the whole dict would publish them.
_COVERAGE_KEYS = (
    "section_count", "implementable_sections", "sections_with_tasks", "gaps",
    "shaped", "empty_sections", "total_items", "done_items", "resolved_items",
    "percent_done", "open_high_fidelity",
)


def canonical(value) -> str:
    """Sorted-key JSON with no extra whitespace. Nested dicts sort too."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_hash(body: dict) -> str:
    """``sha256:`` of the canonical body. The envelope is not part of the hash, and neither is
    ``arbiter.at`` (GRPH-3446): it is when this server read the status, so it moves on every
    read, and counting it would make every pass find every question changed. Only a changed
    ``arbiter.status`` changes the hash."""
    arbiter = body.get("arbiter") if isinstance(body, dict) else None
    if isinstance(arbiter, dict) and "at" in arbiter:
        body = {**body, "arbiter": {k: v for k, v in arbiter.items() if k != "at"}}
    digest = hashlib.sha256(canonical(body).encode("utf-8")).hexdigest()
    return "sha256:" + digest


def _project_id(db: Session, type: str, row) -> str:
    if type == "comment":
        request = db.get(Request, row.request_id)
        return request.project_id if request is not None else ""
    return row.project_id or ""


def _assigned_version(bulk: "_Bulk", type: str, entity_id: str, body_hash: str) -> int:
    """A version in ``0..2^53-1`` that climbs when the body changes.

    The hash of the body stays in ``hash`` and is the no-op skip. The version
    is not that hash: a 63-bit hash is above the console's safe integer, and
    an unordered hash would let a newer edit sort below the stored one.

    The confirmed and the pending row come from ``bulk``, which read them for the whole
    build (GRPH-2797). A ``db.get`` each was two statements per entity, and a miss is
    never answered from the identity map.
    """
    if not bulk.project_id:
        return wire_version(0, 1)
    manifest = bulk.manifests.get((type, entity_id))
    if (manifest is not None and manifest.hash == body_hash
            and version_in_range(manifest.version)):
        return int(manifest.version)
    confirmed = int(manifest.version) if manifest is not None else 0
    pending = bulk.pending.get((type, entity_id))
    captures = int(pending.version) if pending is not None and pending.version else 1
    return wire_version(confirmed, captures)


def entity(db: Session, type: str, id: str) -> dict | None:
    """One ``{type, id, version, hash, body}`` record, or None when ``id`` is not there.

    ``type`` outside the contract is a caller mistake and raises. None is only
    "this id is not an entity of that type", which is a different answer from
    an empty body.
    """
    if type not in BODY_ALLOW:
        raise ValueError(
            f"unknown sync entity type {type!r}; the contract types are "
            f"{', '.join(ENTITY_TYPES)}"
        )
    row = _load(db, type, id)
    if row is None:
        return None
    return _records(db, _project_id(db, type, row), [(type, row)])[0]


def entities(db: Session, project_id: str,
             refs: list[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    """``{(type, id): record}`` for many entities of one project (GRPH-2797).

    The record is the one ``entity`` builds. The reads are not: rows, links, status
    history, actors, holders and versions are each fetched once for the whole list, so
    the statement count does not grow with ``len(refs)``. A PRD's body is still built
    per PRD. A ref that names nothing in this project has no key in the answer, which
    is ``entity``'s None. A type outside the contract raises, as it does there.
    """
    for type, _id in refs:
        if type not in BODY_ALLOW:
            raise ValueError(
                f"unknown sync entity type {type!r}; the contract types are "
                f"{', '.join(ENTITY_TYPES)}"
            )
    rows = _load_many(db, project_id, refs)
    found = [ref for ref in dict.fromkeys(refs) if ref in rows]
    records = _records(db, project_id, [(ref[0], rows[ref]) for ref in found])
    return dict(zip(found, records))


def backfill(db: Session, project_id: str) -> list[dict] | None:
    """Every syncable entity in the project, in a stable order.

    None means the project does not exist. An empty list means it exists and
    has nothing to send — those two are not the same, and a caller that
    treated both as "synced" would report a missing project as caught up.
    """
    if db.get(Project, project_id) is None:
        return None
    items = _items(db, project_id)
    pairs: list[tuple[str, object]] = [("item", item) for item in items]
    pairs += [("prd", prd) for prd in _prds(db, project_id)]
    pairs += [("comment", comment) for comment in _comments(db, project_id)]
    pairs += [("wait", item) for item in items if _is_wait(item)]
    return _records(db, project_id, pairs, whole=True)


def _records(db: Session, project_id: str, pairs: list[tuple[str, object]], *,
             whole: bool = False) -> list[dict]:
    """One record per ``(type, row)``, in order. Every payload build ends here, so every
    one reads through ``_Bulk``. ``whole`` says ``pairs`` is the entire project."""
    items = list({row.id: row for type, row in pairs if type in ("item", "wait")}.values())
    prds = [row for type, row in pairs if type == "prd"]
    comments = [row for type, row in pairs if type == "comment"]
    bulk = _Bulk(db, project_id, items, prds, comments, whole=whole,
                 versions=[(type, _public_id(type, row)) for type, row in pairs])
    with bulk.rendering(db):
        return [_record(db, type, row, bulk) for type, row in pairs]


def backfill_bytes(db: Session, project_id: str) -> bytes | None:
    """The canonical JSON of ``backfill``, or None when the project is absent."""
    rows = backfill(db, project_id)
    if rows is None:
        return None
    return canonical(rows).encode("utf-8")


def entity_hashes(db: Session, project_id: str) -> list[tuple[str, str, str]] | None:
    """``(type, id, hash)`` for every syncable entity, in ``backfill``'s order.

    The hash is the exact ``content_hash`` of the body ``backfill`` would build; only the
    reads differ. Links, status history, holders, link endpoints and actors are fetched
    once for the project, so the query count of items, comments and waits does not grow
    with their number. It carries no body and no version: the status read needs neither.
    A PRD's body is still built per PRD (coverage and grill state are PRD-wide rollups).
    None means the project does not exist, as in ``backfill``.
    """
    if db.get(Project, project_id) is None:
        return None
    items = _items(db, project_id)
    prds = _prds(db, project_id)
    comments = _comments(db, project_id)
    bulk = _Bulk(db, project_id, items, prds, comments)
    out: list[tuple[str, str, str]] = []
    with bulk.rendering(db):
        for item in items:
            out.append(("item", item.key, content_hash(_body(db, "item", item, bulk))))
        for prd in prds:
            out.append(("prd", prd.key, content_hash(_body(db, "prd", prd))))
        for comment in comments:
            out.append(("comment", comment.id,
                        content_hash(_body(db, "comment", comment, bulk))))
        for item in items:
            if _is_wait(item):
                out.append(("wait", item.key, content_hash(_body(db, "wait", item))))
    return out


_CHUNK = 500


def _chunks(values) -> list[list]:
    values = sorted(values)
    return [values[i:i + _CHUNK] for i in range(0, len(values), _CHUNK)]


class _Bulk:
    """What one build's item and comment bodies read, fetched ahead in a fixed number of
    statements. Every lookup a body does goes to a dict here instead of a query. Loading a
    row also puts it in the session's identity map, so the model's own ``key``-style
    lookups (``prd_key``, ``line_key``, ``project``) find it without a statement — while
    ``rendering`` is open and this object holds the rows (the map keeps them weakly).

    ``whole`` says ``items`` is the entire project: status history is then one read of the
    project's item events, and links and their far ends are read by project, not by lists
    of ids, so the number of reads does not grow with the items (GRPH-3442). A part of the
    project (one entity, one flush batch) reads only the events of its own items, so a
    batch does not load the project's whole ledger.
    ``versions`` names the ``(type, id)`` records that need a version: their confirmed and
    pending rows are read here too. None reads neither (``entity_hashes`` has no version).
    """

    def __init__(self, db: Session, project_id: str, items: list[Item], prds: list[Prd],
                 comments: list[RequestComment], *, whole: bool = True,
                 versions: list[tuple[str, str]] | None = None) -> None:
        from app.models import Agent, ApiKey, Line, Link

        self.project_id = project_id
        self.links: dict[str, list] = {}
        endpoints: set[str] = set()
        ids = [item.id for item in items]
        held = set(ids)
        seen: set[int] = set()
        # GRPH-3442: a whole-project build names the project's items by a subquery, not by
        # a list of ids cut every 500, so 2,000 items cost the reads of 20. A link is found
        # by its END, whatever project the link row is filed under, so a link to another
        # project's item is still read.
        touching = None
        if whole and project_id:
            own = select(Item.id).where(Item.project_id == project_id)
            touching = Link.a.in_(own) | Link.b.in_(own)
            link_reads = [select(Link).where(touching)]
        else:
            link_reads = [select(Link).where(Link.a.in_(chunk) | Link.b.in_(chunk))
                          for chunk in _chunks(ids)]
        for read in link_reads:
            for link in db.scalars(read.order_by(Link.id)).all():
                # The subquery is read after ``items`` was: keep only links of these items.
                if link.id in seen or not (link.a in held or link.b in held):
                    continue
                seen.add(link.id)
                endpoints.update((link.a, link.b))
                for end in {link.a, link.b}:
                    self.links.setdefault(end, []).append(link)
        for rows in self.links.values():
            rows.sort(key=lambda row: row.id)
        self._refs: dict[str, str] = {item.id: item.key for item in items}
        # Every item an endpoint names, kept for the host rule (GRPH-3445): who waits on a question.
        self._item_rows: dict[str, Item] = {item.id: item for item in items}
        missing = endpoints - set(self._refs)
        if touching is None:
            for chunk in _chunks(missing):
                for row in db.scalars(select(Item).where(Item.id.in_(chunk))).all():
                    self._refs[row.id] = row.key
                    self._item_rows[row.id] = row
            missing = endpoints - set(self._refs)
            for chunk in _chunks(missing):
                for row in db.scalars(select(Request).where(Request.id.in_(chunk))).all():
                    self._refs[row.id] = row.key
        elif missing:
            # The far ends these items do not cover (another project's item, a request), in
            # two reads however many there are: each id and what its key is rendered from.
            # An item's read also takes what the host rule needs of a ticket waiting on a
            # question (GRPH-3445): its status, holder and builder, kept as a light row.
            ends = select(Link.a).where(touching).union(select(Link.b).where(touching))
            for model, kind in ((Item, "item"), (Request, "request")):
                columns = [model.id, model.number, Project.tag]
                if model is Item:
                    columns += [Item.status, Item.claimed_by, Item.built_by]
                for stored, number, tag, *more in db.execute(
                        select(*columns)
                        .join(Project, Project.id == model.project_id)
                        .where(model.id.in_(ends))).all():
                    key = tagging.render(tag, kind, number)
                    self._refs.setdefault(stored, key)
                    if more and stored not in self._item_rows:
                        self._item_rows[stored] = SimpleNamespace(
                            id=stored, number=number, key=key, status=more[0],
                            claimed_by=more[1], built_by=more[2])
        # Item before request, as ``render_ref`` tries them; an unknown id stands for itself.

        self.events: dict[str, list] = {}
        history = select(Event).where(
            Event.target_type == "item", Event.project_id == project_id)
        if whole:
            scopes = [history]
        else:
            # An event names its item by stored id or by key, as ``_status_history`` reads.
            targets = {item.id for item in items} | {item.key for item in items}
            scopes = [history.where(Event.target_id.in_(chunk)) for chunk in _chunks(targets)]
        for scope in scopes:
            for row in db.scalars(scope.order_by(Event.id)).all():
                self.events.setdefault(row.target_id, []).append(row)

        # The identity map answers ``prd_key`` and ``line_key`` while these are held. The
        # PRD read takes EVERY row holding these ids, whatever its project: a stored PRD id
        # can be shared by two projects, and ``rendering`` registers the set as complete.
        self._held: list = [db.get(Project, project_id)] if project_id else []
        for chunk in _chunks({i.line_id for i in items if i.line_id}):
            self._held += db.scalars(select(Line).where(Line.id.in_(chunk))).all()
        self._prd_ids = {i.prd_id for i in items if i.prd_id}
        for chunk in _chunks(self._prd_ids):
            self._held += db.scalars(select(Prd).where(Prd.id.in_(chunk))).all()

        self.manifests: dict[tuple[str, str], SyncManifest] = {}
        self.pending: dict[tuple[str, str], SyncOutbox] = {}
        if versions is not None and project_id:
            for model, into in ((SyncManifest, self.manifests), (SyncOutbox, self.pending)):
                stored = select(model).where(model.project_id == project_id)
                if whole:
                    scopes = [stored]
                else:
                    by_type: dict[str, set[str]] = {}
                    for type, entity_id in versions:
                        by_type.setdefault(type, set()).add(entity_id)
                    scopes = [
                        stored.where(model.entity_type == type, model.entity_id.in_(chunk))
                        for type, ids in sorted(by_type.items()) for chunk in _chunks(ids)
                    ]
                for scope in scopes:
                    for row in db.scalars(scope).all():
                        into[(row.entity_type, row.entity_id)] = row

        self.holders_on = holders_allowed(db, project_id)
        # GRPH-3442: the `triage` facts, read once for this build and only behind the
        # `triage_facts` gate at the `full` level. Never on a digest.
        self.triage: dict[str, dict] = {}
        self.triage_sent = triage_facts_sent(db, project_id)
        if self.triage_sent and items:
            from app.services import triage as triage_svc

            self.triage = triage_svc.sync_facts(db, project_id, items, self.events)
        self.triage_on = self.holders_on and triage_facts_allowed(db, project_id)
        self.share_details = details_shared(db, project_id)
        # GRPH-3445: host and recommendations, behind the second gate. The rulings and the
        # agents a host is read from are fetched here, once per build.
        self.details_on = detail_fields_allowed(db, project_id)
        self.rulings: dict[str, list] = {}
        self.arbiter_on: bool | None = None  # read once per build, on first use (GRPH-3446)
        self.askers: dict[str, Item | None] = {}
        self.host_agents: dict[str, object] = {}
        if self.details_on:
            from app.models import Agent, Ruling

            # One statement for the whole build's rulings, as for its other whole-build reads;
            # a part of the project reads its own items'.
            wanted = {i.id for i in items}
            scopes = ([select(Ruling).where(Ruling.project_id == project_id)] if whole else
                      [select(Ruling).where(Ruling.item_id.in_(chunk))
                       for chunk in _chunks(wanted)])
            for scope in scopes:
                for row in db.scalars(scope.order_by(Ruling.id)).all():
                    if row.item_id in wanted:
                        self.rulings.setdefault(row.item_id, []).append(row)
            self.askers = {
                i.id: self.first_dependant_of(i) for i in items if _is_question(i)}
            host_ids = {a for i in items
                        if (a := _host_agent_id(i, self.askers.get(i.id)))}
            if whole and project_id:
                # The agents the project's own items name, by a subquery: one statement however
                # many items. Not every agent the project ever registered.
                own = Item.project_id == project_id
                named = (Agent.id.in_(select(Item.claimed_by).where(own))
                         | Agent.id.in_(select(Item.built_by).where(own)))
                for agent in db.scalars(select(Agent).where(named)):
                    self.host_agents[agent.id] = agent
            # What is left: agents only a waiting ticket in another project names.
            left = host_ids - set(self.host_agents)
            if left:
                for agent in db.scalars(select(Agent).where(Agent.id.in_(left))).all():
                    self.host_agents[agent.id] = agent
        self.agent_hosts: tuple[str, ...] = (
            () if self.share_details else agent_hosts(db, project_id))
        self.people: dict[str, User] = {}
        self.agents: dict[str, object] = {}
        self.api_keys: dict[str, object] = {}
        self.users: dict[str, User] = {}
        self._handles: dict[str, str] = {}
        user_ids = {row.actor_id for rows in self.events.values() for row in rows if row.actor_id}
        user_ids.update(c.author_user_id for c in comments if c.author_user_id)
        if self.holders_on:
            self.people = _assignable_by_handle(db, project_id)
            user_ids.update(user.id for user in self.people.values())
            holder_ids = {i.claimed_by.strip() for i in items if (i.claimed_by or "").strip()}
            for chunk in _chunks(holder_ids):
                for agent in db.scalars(select(Agent).where(Agent.id.in_(chunk))).all():
                    self.agents[agent.id] = agent
            key_ids = {a.api_key_id for a in self.agents.values() if a.api_key_id}
            for chunk in _chunks(key_ids):
                for key in db.scalars(select(ApiKey).where(ApiKey.id.in_(chunk))).all():
                    self.api_keys[key.id] = key
            user_ids.update(k.user_id for k in self.api_keys.values() if k.user_id)
        for chunk in _chunks(user_ids):
            for user in db.scalars(select(User).where(User.id.in_(chunk))).all():
                self.users[user.id] = user

    def first_dependant_of(self, question: Item) -> Item | None:
        """The first unfinished ticket that waits on ``question``: ``triage.first_dependant`` of
        the dependency links already read for this build (``a`` depends on ``b``)."""
        from app.services import triage as triage_svc

        found = []
        for link in self.links.get(question.id, []):
            if link.type == "dependency" and link.b == question.id:
                ticket = self._item_rows.get(link.a)
                if ticket is not None and ticket.status != "done":
                    found.append(ticket)
        return triage_svc.first_dependant(found)

    def render_ref(self, stored_id: str) -> str:
        return self._refs.get(stored_id, stored_id)

    def project_handle(self, db: Session, user: User) -> str:
        from app.services import handles

        if user.id not in self._handles:
            self._handles[user.id] = handles.project_handle(db, user, self.project_id) or ""
        return self._handles[user.id]

    def events_of(self, item: Item) -> list:
        """The item's ledger rows, whether they name it by key or by stored id."""
        return self.events.get(item.key, []) + (
            self.events.get(item.id, []) if item.id != item.key else [])

    @contextmanager
    def rendering(self, db: Session):
        """Open while bodies are built. ``LedgerSession.get(Prd, stored_id)`` answers a
        string id from the identity map only while the session says the map holds every
        row with that id; outside this it is a statement per item that names a PRD."""
        complete = db.info.setdefault("gb_complete_ids", {})
        before = complete.get(Prd)
        # An outer registration still holds its own rows, so both sets stay complete.
        complete[Prd] = self._prd_ids if before is None else (set(before) | self._prd_ids)
        try:
            yield self
        finally:
            if before is None:
                complete.pop(Prd, None)
            else:
                complete[Prd] = before


def allow(source: dict, type: str) -> dict:
    """The allow-listed keys only, each one required.

    A missing key raises. Dropping a key on the floor would make the body
    look like a shorter allow-list, and the exact-set test would be the only
    thing that noticed — if it noticed.
    """
    keys = BODY_ALLOW[type]
    missing = [key for key in keys if key not in source]
    if missing:
        raise KeyError(f"{type} payload is missing {', '.join(missing)}")
    return {key: source[key] for key in keys}


def _record(db: Session, type: str, row, bulk: "_Bulk") -> dict:
    body = _body(db, type, row, bulk)
    digest = content_hash(body)
    entity_id = _public_id(type, row)
    return {
        "type": type,
        "id": entity_id,
        "version": _assigned_version(bulk, type, entity_id, digest),
        "hash": digest,
        "body": body,
    }


def _body(db: Session, type: str, row, bulk: "_Bulk | None" = None) -> dict:
    # No build passes ``bulk=None`` (GRPH-2797): ``_records`` and ``entity_hashes`` are the
    # only callers. The per-row reads below it stay as the reference the bulk test compares
    # against, and because ``holders`` is also read one item at a time by the digest.
    if type == "item":
        return _item_body(db, row, bulk)
    if type == "prd":
        return _prd_body(db, row)
    if type == "comment":
        return _comment_body(db, row, bulk)
    return _wait_body(db, row)


def _item_body(db: Session, item: Item, bulk: "_Bulk | None" = None) -> dict:
    # The item read's values, field by field, then cut to the allow-list. Not
    # ``item_dict`` itself: it also renders ``found_during`` and ``question_state``, a
    # statement or two per item for fields this body drops (GRPH-2797), and returning it
    # whole puts assignee and claimed_by on the wire. The leak test is the check that the
    # cut happened; the bulk test pins these eight to ``item_dict``'s.
    source = {
        "title": item.title,
        "description": item.description or "",
        "acceptance": _acceptance(item),
        "evidence": list(item.evidence or []),
        "blocker": item.blocker or "",
        "links": _links(db, item, bulk),
        "tags": list(item.tags or []),
        "touchpoints": list(item.touchpoints or []),
        "status": item.status,
        "kind": item.kind or "",
        "prd_id": item.prd_key,
        "line_id": item.line_key,
        "status_history": _status_history(db, item, bulk),
    }
    body = allow(source, "item")
    if bulk.triage_on if bulk is not None else triage_facts_allowed(db, item.project_id):
        question = question_of(item, bulk.events_of(item) if bulk is not None else None, db)
        if question is not None:
            body["question"] = question
    if bulk.holders_on if bulk is not None else holders_allowed(db, item.project_id):
        body.update(holders(db, item, bulk))
    if bulk is not None and bulk.triage_sent and item.id in bulk.triage:
        facts = dict(bulk.triage[item.id])
        if "since" in facts:
            facts["since"] = _iso(facts["since"])
        body["triage"] = facts
    if bulk.details_on if bulk is not None else detail_fields_allowed(db, item.project_id):
        body.update(item_details(db, item, bulk, body.get("question")))
    return body


def detail_fields_allowed(db: Session, project_id: str | None) -> bool:
    """May item records carry ``host`` and ``recommendations``? The sharing setting is on and
    the console stored ``on`` for it (``lifecycle.detail_fields_on``)."""
    from app.models import SyncProject
    from app.services import project_sync_lifecycle

    if not project_id:
        return False
    return project_sync_lifecycle.detail_fields_on(db, db.get(SyncProject, project_id))


def _is_question(item: Item) -> bool:
    decision = item.decision if isinstance(item.decision, dict) else {}
    return bool(decision.get("question"))


def _host_agent_id(item: Item, asker: Item | None) -> str:
    """The agent whose host the record names, by Triage's own rule (``triage.outpost_agent_id``)."""
    from app.services import triage as triage_svc

    return (triage_svc.outpost_agent_id(item, asker) or "").strip()


def _host_of(db: Session, item: Item, bulk: "_Bulk | None") -> str:
    """The host by ``projects.outpost_host``, Triage's rule. "" when no agent or no host is
    recorded: Triage's words for those ("Host not recorded") are never sent."""
    from app.models import Agent
    from app.services import alerts as alerts_svc
    from app.services import projects as projects_svc
    from app.services import triage as triage_svc

    if bulk is not None:
        asker = bulk.askers.get(item.id)
    else:
        asker = (triage_svc.first_dependant(
            alerts_svc.unfinished_dependants(db, [item.id]).get(item.id, []))
            if _is_question(item) else None)
    agent_id = _host_agent_id(item, asker)
    if not agent_id:
        return ""
    agent = bulk.host_agents.get(agent_id) if bulk is not None else db.get(Agent, agent_id)
    if agent is None:
        return ""
    caps = agent.capabilities if isinstance(agent.capabilities, dict) else {}
    return projects_svc.outpost_host(caps.get("host"), agent.label or "")


def _based_on(row) -> str:
    parts = [f"{s.get('kind', '')} {s.get('ref', '')}".strip()
             for s in (row.sources or []) if isinstance(s, dict)]
    return ", ".join(p for p in parts if p) or (row.nothing_recorded or "")


def item_details(db: Session, item: Item, bulk: "_Bulk | None", question: dict | None) -> dict:
    """``host`` and ``recommendations`` for one item, each only when there is something to say.

    An arbiter recommendation chosen to be answered first is left out until the question is
    answered (``rulings.to_dict``'s rule), and nothing else in the record carries it. While
    one is held back, ``recommendations`` is sent only if the asker made one: an empty list
    would say there are none. It is also left out when every stored recommendation is for
    another version of the question."""
    from app.services import rulings as rulings_svc

    out: dict = {}
    host = _host_of(db, item, bulk)
    if host:
        out["host"] = host
    if question is None:
        return out
    decision = item.decision if isinstance(item.decision, dict) else {}
    version = question["version"]
    recs: list[dict] = []
    asked = decision.get("asker_recommendation")
    if isinstance(asked, dict):
        answer = str(asked.get("option") or asked.get("text") or "").strip()
        if answer:
            rec = {"from": "asker", "answer": answer, "version": version}
            why = str(asked.get("reason") or "").strip()
            if why:
                rec["why"] = why
            for key, stored in (("model", "asker_model"), ("harness", "asker_harness")):
                value = str(decision.get(stored) or "").strip()
                if value:
                    rec[key] = _short(value)
            recs.append(rec)
    rows = (bulk.rulings.get(item.id, []) if bulk is not None
            else rulings_svc.rows_for(db, [item]).get(item.id, []))
    digest = rulings_svc.question_version(item)
    answered = item.status == "done" or bool(decision.get("answer"))
    current = [r for r in rows if r.question_version == digest]
    hidden = False
    for row in current:
        if row.kind != "recommend":
            continue
        if row.answer_first and not answered:
            hidden = True
            continue
        answer = str(row.option or row.text or "").strip()
        if not answer:
            continue
        rec = {"from": "arbiter", "answer": answer, "version": version}
        why = str(row.reason or "").strip()
        if (row.purpose_conflict or "").strip():
            why = (f"{why} Goes against the project's purpose: "
                   f"{row.purpose_conflict.strip()}").strip()
        if why:
            rec["why"] = why
        based_on = _based_on(row)
        if based_on:
            rec["based_on"] = based_on
        for key in ("model", "harness"):
            value = str(getattr(row, key) or "").strip()
            if value:
                rec[key] = _short(value)
        recs.append(rec)
        break
    stale_only = bool(rows) and not current
    if recs or not (hidden or stale_only):
        out["recommendations"] = recs
    out["arbiter"] = arbiter_of(db, item, rows, bulk)
    return out


def arbiter_of(db: Session, item: Item, rows: list, bulk: "_Bulk | None") -> dict:
    """``{status, at}`` for a question (GRPH-3446): ``rulings.sync_status`` and the moment this
    server read it. Whether the arbiter is on is ``arbiter_config.arbiter_is_on``, the one
    function that knows a project on Follow takes the server's setting; the project's own
    column is never read here."""
    from app.services import arbiter_config
    from app.services import rulings as rulings_svc

    on = getattr(bulk, "arbiter_on", None) if bulk is not None else None
    if on is None:
        project = db.get(Project, item.project_id)
        on = project is not None and arbiter_config.arbiter_is_on(db, project)
        if bulk is not None:
            bulk.arbiter_on = on
    now = datetime.now(timezone.utc)
    return {"status": rulings_svc.sync_status(db, item, rows, arbiter_on=on, now=now),
            "at": now.isoformat()}


def question_of(item: Item, events=None, db: Session | None = None) -> dict | None:
    """``{text, options, version}`` of the question this ticket asks, plus ``answer`` (the
    answer's text) once there is one; an open question has no ``answer`` key. None for a ticket
    that asks nothing. The version is ``rulings.sync_question_version``: it changes on every
    edit of the text or options and on every undone answer, and never repeats."""
    from app.services import rulings as rulings_svc

    decision = item.decision if isinstance(item.decision, dict) else {}
    if not decision.get("question"):
        return None
    version = (rulings_svc.sync_question_version(item, events) if events is not None
               else rulings_svc.sync_question_version_for(db, item))
    out = {
        "text": str(decision.get("question") or ""),
        "options": [str(o) for o in (decision.get("options") or [])],
        "version": version,
    }
    if isinstance(decision.get("answer"), dict) and decision["answer"]:
        out["answer"] = _answer_text(decision)
    return out


def details_shared(db: Session, project_id: str | None) -> bool:
    """Is the project's sharing setting on (and allowed by its level)? Then labels go whole."""
    from app.models import SyncProject
    from app.services import project_sync_lifecycle

    if not project_id:
        return False
    return project_sync_lifecycle.details_may_go_out(db.get(SyncProject, project_id))


def triage_facts_sent(db: Session, project_id: str | None) -> bool:
    """May this project's item records carry `triage` (GRPH-3442)? The console listed and
    stored `triage_facts`, and the project's effective level is `full`."""
    from app.models import SyncProject
    from app.services import project_sync_lifecycle as lifecycle

    if not project_id:
        return False
    mapping = db.get(SyncProject, project_id)
    return (lifecycle.effective_sync(mapping) == lifecycle.EFFECTIVE_FULL
            and lifecycle.triage_facts_on(db, mapping))


def agent_hosts(db: Session, project_id: str | None) -> tuple[str, ...]:
    """The hosts the project's agents registered with, longest first."""
    from app.models import Agent

    if not project_id:
        return ()
    found: set[str] = set()
    for caps in db.scalars(select(Agent.capabilities).where(Agent.project_id == project_id)):
        host = caps.get("host") if isinstance(caps, dict) else None
        if isinstance(host, str) and host.strip():
            found.add(host.strip())
    return tuple(sorted(found, key=lambda h: (-len(h), h)))


def short_agent_label(label: str, hosts: "tuple[str, ...] | list[str]" = ()) -> str:
    """An agent label without its host: everything from ``@`` on goes, and so does any
    recorded host wherever it appears. Nothing left means ``agent``. A person's name is
    never passed through this. A later Live snapshot must use it for its labels too."""
    text = (label or "").split("@", 1)[0]
    for host in sorted({h for h in hosts if h}, key=lambda h: (-len(h), h)):
        text = text.replace(host, " ")
    return " ".join(text.split()) or "agent"


def triage_facts_allowed(db: Session, project_id: str | None) -> bool:
    """Has the console stored a report naming ``triage_facts`` for this project?"""
    from app.models import SyncProject
    from app.services import project_sync_lifecycle

    if not project_id:
        return False
    return project_sync_lifecycle.triage_facts_on(db, db.get(SyncProject, project_id))


def _declared(caps: object, key: str) -> str:
    value = caps.get(key) if isinstance(caps, dict) else None
    return value.strip() if isinstance(value, str) else ""


def holders_allowed(db: Session, project_id: str | None) -> bool:
    """Does this project's effective level, as the console stored it, let holders out?"""
    from app.models import SyncProject
    from app.services import project_sync_lifecycle

    if not project_id:
        return False
    return project_sync_lifecycle.holders_on(db.get(SyncProject, project_id))


def _person(db: Session, user: User, project_id: str | None,
            bulk: "_Bulk | None" = None) -> dict:
    """``{id, name}`` exactly as ``push_assignable_people`` names the person. A name that is
    itself an address is not a name: the project handle (or the id) stands in."""
    from app.services import handles

    name = (user.name or "").strip()
    if not name or _looks_email(name):
        handle = (bulk.project_handle(db, user) if bulk is not None
                  else handles.project_handle(db, user, project_id))
        name = (handle or "").strip() or user.id
    return {"id": user.id, "name": name}


def _assignable_by_handle(db: Session, project_id: str) -> dict[str, User]:
    from app.services import handles, triage

    out: dict[str, User] = {}
    for user in triage.assignable_people(db, project_id):
        # The project handle is what `_apply_assign` writes; the account handle is what a
        # project with no org falls back to, and `project_handle` already returns it then.
        for handle in {handles.project_handle(db, user, project_id), user.id}:
            if handle:
                out.setdefault(handle, user)
    return out


def holders(db: Session, item: Item, bulk: "_Bulk | None" = None) -> dict:
    """``assignee`` and ``held_by`` for one item, each only when there is one to name.

    ``assignee`` is a person this project lists as assignable; an assignee that is an agent,
    or a handle nobody here holds, is not sent (its id would be an agent or seat id).
    ``held_by`` is the lease: an agent is named by its label, with ``owner`` (its key's user)
    and ``agent_kind`` (its declared vendor). The agent id itself never leaves.
    """
    from app.models import Agent, ApiKey

    people = bulk.people if bulk is not None else _assignable_by_handle(db, item.project_id)
    out: dict = {}
    assignee = people.get((item.assignee or "").strip())
    if assignee is not None:
        out["assignee"] = _person(db, assignee, item.project_id, bulk)
    holder = (item.claimed_by or "").strip()
    if not holder:
        asked = _asked_by(db, item, bulk)
        if asked is not None:
            out["asked_by"] = asked
        return out
    agent = bulk.agents.get(holder) if bulk is not None else db.get(Agent, holder)
    if agent is not None:
        label = (agent.label or "").strip()
        if not label or _looks_email(label) or holder in label:
            label = "agent"
        elif not (bulk.share_details if bulk is not None
                  else details_shared(db, item.project_id)):
            label = short_agent_label(label, bulk.agent_hosts if bulk is not None
                                      else agent_hosts(db, item.project_id))
        held: dict = {"kind": "agent", "label": label}
        if bulk is not None:
            key = bulk.api_keys.get(agent.api_key_id) if agent.api_key_id else None
            owner = bulk.users.get(key.user_id) if key is not None and key.user_id else None
        else:
            key = db.get(ApiKey, agent.api_key_id) if agent.api_key_id else None
            owner = db.get(User, key.user_id) if key is not None and key.user_id else None
        if owner is not None:
            held["owner"] = _person(db, owner, item.project_id, bulk)
        vendor = (agent.capabilities or {}).get("vendor") if isinstance(
            agent.capabilities, dict) else None
        if isinstance(vendor, str) and vendor.strip():
            held["agent_kind"] = vendor.strip()
        if bulk.triage_on if bulk is not None else triage_facts_allowed(db, item.project_id):
            for key in ("model", "harness"):
                value = _declared(agent.capabilities, key)
                if value:
                    held[key] = _short(value)
        out["held_by"] = held
        asked = _asked_by(db, item, bulk)
        if asked is not None:
            out["asked_by"] = asked
        return out
    person = people.get(holder)
    if person is not None:
        out["held_by"] = {"kind": "person",
                          "label": _person(db, person, item.project_id, bulk)["name"]}
    else:
        # A lease under a name this box cannot place (a key name, a removed agent). The
        # string itself may be a seat or key id, so only the fact of the hold goes out.
        out["held_by"] = {"kind": "agent", "label": "agent"}
    asked = _asked_by(db, item, bulk)
    if asked is not None:
        out["asked_by"] = asked
    return out


def _short(value: str) -> str:
    return short_agent_label(value)


def _asked_by(db: Session, item: Item, bulk: "_Bulk | None" = None) -> dict | None:
    """``{kind, label, model?, harness?}`` for the agent that asked an open question, from
    what was stored when it asked (``decision.asked_by``, ``asker_model``, ``asker_harness``).
    The asker's current model is never looked up. Nothing of the agent's id goes out: the
    label is ``agent`` unless the agent row still exists with a plain label."""
    from app.models import Agent
    from app.services import waits as waits_svc

    if not (bulk.triage_on if bulk is not None else triage_facts_allowed(db, item.project_id)):
        return None
    decision = item.decision if isinstance(item.decision, dict) else {}
    if (not decision or decision.get("answer") or item.status == "done"
            or not waits_svc.is_decision_wait(item)):
        return None
    asker = str(decision.get("asked_by") or "").strip()
    model = str(decision.get("asker_model") or "").strip()
    harness = str(decision.get("asker_harness") or "").strip()
    if not (asker or model or harness):
        return None
    label = "agent"
    row = db.get(Agent, asker) if asker else None
    if row is not None:
        text = (row.label or "").strip()
        if text and not _looks_email(text) and asker not in text:
            label = short_agent_label(text, bulk.agent_hosts if bulk is not None
                                      else agent_hosts(db, item.project_id))
    out: dict = {"kind": "agent", "label": label}
    if model:
        out["model"] = _short(model)
    if harness:
        out["harness"] = _short(harness)
    return out


def _prd_body(db: Session, prd: Prd) -> dict:
    baseline = prds_svc.baseline_of(db, prd.id, project_id=prd.project_id)
    # None is "never baselined". An empty string would read as a hash of an
    # empty body, which is a different fact (a baseline that is empty).
    baseline_hash = prds_svc.body_hash(baseline.body) if baseline is not None else None
    full = prds_svc.coverage(db, prd)
    source = {
        "body": prd.body or "",
        "sections": prds_svc.parse_sections(prd.body or ""),
        "grill_state": _grill_state(db, prd),
        "baseline_hash": baseline_hash,
        "version": prd.version or "",
        "coverage": {key: full[key] for key in _COVERAGE_KEYS},
    }
    return allow(source, "prd")


def _comment_body(db: Session, comment: RequestComment,
                  bulk: "_Bulk | None" = None) -> dict:
    source = {
        "text": comment.body or "",
        "answer": "",
        "timestamps": {"created_at": _iso(comment.created_at)},
        "actor": _display_actor(
            db, actor_id=comment.author_user_id or "", actor_label="", bulk=bulk,
        ) or (comment.author_kind or ""),
    }
    return allow(source, "comment")


def _wait_body(db: Session, item: Item) -> dict:
    decision = item.decision if isinstance(item.decision, dict) else {}
    answer = decision.get("answer") if isinstance(decision.get("answer"), dict) else {}
    by = answer.get("by") if isinstance(answer.get("by"), dict) else {}
    # ``by.agent`` is a seat or agent id. The label is the display name only.
    source = {
        "text": str(decision.get("question") or item.title or ""),
        "answer": _answer_text(decision),
        "timestamps": {
            "created_at": _iso(item.created_at),
            "answered_at": _iso_unix(answer.get("at")),
        },
        "actor": _display_actor(db, actor_label=str(by.get("user") or "")),
    }
    return allow(source, "wait")


def _acceptance(item: Item) -> list[str]:
    from app.services.fleet import extract_acceptance_clauses

    return extract_acceptance_clauses(item.description or "")


def _links(db: Session, item: Item, bulk: "_Bulk | None" = None) -> list[dict]:
    from app.models import Link

    if bulk is not None:
        rows = bulk.links.get(item.id, [])
    else:
        rows = db.scalars(select(Link).where(
            (Link.a == item.id) | (Link.b == item.id)).order_by(Link.id)).all()
    ref = bulk.render_ref if bulk is not None else (
        lambda stored: items_svc.render_ref(db, stored))
    return [{
        "type": link.type,
        "a": ref(link.a),
        "b": ref(link.b),
        "reason": link.reason or "",
    } for link in rows]


def _status_history(db: Session, item: Item, bulk: "_Bulk | None" = None) -> list[dict]:
    """Status transitions from the audit log, as label, time and status.

    The event's ``meta`` is not copied. It carries evidence and the actor's
    id, and copying it would publish both. A row with no status string is not
    a status change.
    """
    ids = [item.id] if item.key == item.id else [item.id, item.key]
    if bulk is not None:
        rows = sorted((e for i in ids for e in bulk.events.get(i, [])), key=lambda e: e.id)
    else:
        rows = db.scalars(select(Event).where(
            Event.target_type == "item",
            Event.target_id.in_(ids),
        ).order_by(Event.id)).all()
    out = []
    for row in rows:
        meta = row.meta or {}
        status = meta.get("status")
        if not isinstance(status, str) or status not in items_svc.STATUSES:
            continue
        out.append({
            "at": _iso(row.ts),
            "status": status,
            "actor": _display_actor(
                db, actor_id=row.actor_id or "", actor_label=row.actor_label or "",
                bulk=bulk, agent_actor=row.actor_type == "agent",
                project_id=item.project_id,
            ),
        })
    return out


def _grill_state(db: Session, prd: Prd) -> dict:
    """Grill outcomes without the transcript.

    ``grill_state()`` returns every turn's text. That text is the transcript
    this payload does not carry. Counts and outcomes are the state.
    """
    from app.models import GrillTurn
    from sqlalchemy import func

    questions = db.scalar(select(func.count()).select_from(GrillTurn).where(
        GrillTurn.project_id == prd.project_id, GrillTurn.prd_id == prd.id,
        GrillTurn.role == "agent")) or 0
    done = prds_svc.completion(db, prd.id, project_id=prd.project_id)
    dimensions = {
        name: {"outcome": row["outcome"]}
        for name, row in done["dimensions"].items()
    }
    answers = int(done["answers"])
    return {
        "questions": int(questions),
        "answers": answers,
        "grilled": answers > 0,
        "complete": bool(done["complete"]),
        "graded": bool(done["graded"]),
        "outstanding": list(done["outstanding"]),
        "deferred": list(done["deferred"]),
        "dimensions": dimensions,
    }


def _looks_email(value: str) -> bool:
    if "@" not in value or value.count("@") != 1:
        return False
    local, domain = value.split("@", 1)
    return bool(local) and "." in domain and " " not in value


def _display_actor(db: Session, *, actor_id: str = "", actor_label: str = "",
                   bulk: "_Bulk | None" = None, agent_actor: bool = False,
                   project_id: str | None = None) -> str:
    """A display label, never a box user id.

    ``SyncLink`` has the engineer's ``linked_email`` and no org member list.
    Until that list is stored, an email is not a label: a known user is named
    by handle, and a label that is itself an address is dropped.
    """
    if not actor_id:
        user = None
    else:
        user = bulk.users.get(actor_id) if bulk is not None else db.get(User, actor_id)
    if user is not None:
        return (user.handle or user.name or "").strip()
    label = (actor_label or "").strip()
    if _looks_email(label):
        return ""
    if agent_actor and label and user is None:
        if bulk is not None:
            if not bulk.share_details:
                return short_agent_label(label, bulk.agent_hosts)
        elif not details_shared(db, project_id):
            return short_agent_label(label, agent_hosts(db, project_id))
    return label


def _answer_text(decision: dict) -> str:
    answer = decision.get("answer")
    if not answer:
        return ""
    if isinstance(answer, str):
        return answer
    if not isinstance(answer, dict):
        return ""
    choice = str(answer.get("choice") or "")
    text = str(answer.get("text") or "")
    if choice and text:
        return f"{choice}: {text}"
    return choice or text


def _load(db: Session, type: str, id: str):
    from app.services import keys

    if type in ("item", "wait"):
        item = db.get(Item, keys.resolve_item(db, id) or id)
        if item is None:
            return None
        if type == "wait" and not _is_wait(item):
            return None
        return item
    if type == "prd":
        return db.get(Prd, keys.resolve_prd(db, id) or id)
    if type == "comment":
        return db.get(RequestComment, id)
    return None


def _load_many(db: Session, project_id: str,
               refs: list[tuple[str, str]]) -> dict[tuple[str, str], object]:
    """``_load`` for many refs of one project: ``{(type, id): row}``, misses left out.

    A key in the project's current tag is read by number, one statement per kind and
    chunk. Anything else (a retired tag, a legacy key, a stored id) goes to ``_load`` one
    at a time, and counts only when the row is this project's.
    """
    project = db.get(Project, project_id)
    if project is None:
        return {}
    out: dict[tuple[str, str], object] = {}
    slow: list[tuple[str, str]] = []
    numbered: dict[str, dict[int, list[tuple[str, str]]]] = {"item": {}, "prd": {}}
    comment_ids: set[str] = set()
    for ref in dict.fromkeys(refs):
        type, id = ref
        if type == "comment":
            comment_ids.add(id)
            continue
        kind = "prd" if type == "prd" else "item"
        parsed = tagging.parse(id)
        if parsed and parsed[0] == (project.tag or "").upper() and parsed[1] == kind:
            numbered[kind].setdefault(parsed[2], []).append(ref)
        else:
            slow.append(ref)
    for kind, model in (("item", Item), ("prd", Prd)):
        wanted = numbered[kind]
        found: set[int] = set()
        for chunk in _chunks(wanted):
            for row in db.scalars(select(model).where(
                    model.project_id == project_id, model.number.in_(chunk))).all():
                found.add(row.number)
                for ref in wanted[row.number]:
                    out[ref] = row
        slow += [ref for number, named in wanted.items() if number not in found
                 for ref in named]
    for chunk in _chunks(comment_ids):
        for row in db.scalars(
                select(RequestComment)
                .join(Request, Request.id == RequestComment.request_id)
                .where(Request.project_id == project_id, RequestComment.id.in_(chunk))).all():
            out[("comment", row.id)] = row
    for ref in slow:
        row = _load(db, *ref)
        if row is not None and _project_id(db, ref[0], row) == project_id:
            out[ref] = row
    return {ref: row for ref, row in out.items() if ref[0] != "wait" or _is_wait(row)}


def _public_id(type: str, row) -> str:
    if type == "comment":
        return row.id
    return row.key


def _is_wait(item: Item) -> bool:
    if isinstance(item.decision, dict) and item.decision:
        return True
    return bool(waits_svc.wait_tags_on(item))


def _items(db: Session, project_id: str) -> list[Item]:
    return list(db.scalars(
        select(Item).where(Item.project_id == project_id).order_by(Item.number, Item.id)
    ).all())


def _prds(db: Session, project_id: str) -> list[Prd]:
    return list(db.scalars(
        select(Prd).where(Prd.project_id == project_id).order_by(Prd.number, Prd.id)
    ).all())


def _comments(db: Session, project_id: str) -> list[RequestComment]:
    return list(db.scalars(
        select(RequestComment)
        .join(Request, Request.id == RequestComment.request_id)
        .where(Request.project_id == project_id)
        .order_by(RequestComment.created_at, RequestComment.id)
    ).all())


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _iso_unix(value) -> str:
    if not isinstance(value, int):
        return ""
    return datetime.fromtimestamp(value, timezone.utc).isoformat()
