"""Auditor export: who built, reviewed and checked each merged change (GRPH-P97 §4, GRPH-3125).

A READ over what the box already stores, for one time range, in JSON and CSV. One row per
merged change, carrying:

- the item, its pull request and its merge commit;
- the builder and reviewer agents, and the users they resolve to (`person_independence`);
- agent independence, person independence and the `reviewer_diversity` predicate;
- every attestation on the item, each with its commit and run reference;
- the security scans recorded at the merged head.

A change is MERGED when the box holds a record that it landed: the gbfleet Merger's merge
receipt, an owner close with `on_base`, or GitHub's own word that its pull request merged
(the CI pull's `forge:` note). It is placed in the range by its MERGE TIME, which is read from:

1. the `forge:` note — the time GitHub gives for the merge;
2. else the end of the item's last `waiting_to_merge` flow stage — when the box saw the merge
   receipt land.

A merged change with neither has no merge time the box recorded. It is never dropped and
never guessed into the range: it goes in the separate `merge_time_unknown` section, in both
formats, so the reader knows it exists.

Absence never reads as clean. A field the box has no record of is `data_missing` with the
reason, never an empty cell that could pass for "nothing to report": no merge commit, an
attestation with no run reference, no security scan at the merged head.

Every piece of evidence is included as it stood at the merged head (GRPH-3127), whenever it
was recorded, and carries its own `recorded_at` even when that falls outside the range. A piece
recorded after the merge is flagged `after_merge: true`, so an auditor can see it did not gate
the merge. Where either time is unrecorded, `after_merge` is `data_missing` with the reason —
never a `false` that would claim the piece came first. A change built and reviewed by the same
agent is marked `self_reviewed`.

Evidence that is gone does not take its change with it (GRPH-3129). Nothing purges evidence
today, but a future retention policy might: a change merged inside the range always appears,
and each piece of its evidence the box no longer holds — no attestation left on the item, no
scan at its merged head — is `data_missing` with the reason. A field that cannot be read at all
(a malformed record) is `data_missing` for that field alone, so one bad row never fails the
export as a whole and never silently drops the change.

People are shown by NAME, never by email address (GRPH-3131), in both files. A user's name
that is empty or is itself an email address falls back to their handle, and any email-shaped
text left anywhere in the export (a title, a predicate's detail) is withheld before it leaves
`build`. Only a project owner or admin may download it (the route enforces that).

This export states evidence; it is not an attestation of compliance. It carries no verdict,
total or percentage.
"""
# area: accounts
from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import CodeScan, FlowStage, Item, User
from app.services import fleet as fleet_svc
from app.services import handles
from app.services import flow_stages
from app.services import items as items_svc
from app.services import person_independence as pi
from app.services import scans as scans_svc

DATA_MISSING = "data_missing"
MERGE_TIME_UNKNOWN = "merge_time_unknown"

NOTICE = ("Evidence for an auditor, read from this Graphban box. It is not an attestation of "
          "compliance and carries no verdict, total or percentage.")

#: What an email address in the export is replaced with (GRPH-3131).
EMAIL_WITHHELD = "[email withheld]"
_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")

#: Where a merge time was read from.
SOURCE_GITHUB = "github"
SOURCE_FLOW_STAGE = "flow_stage"

CSV_COLUMNS = (
    "section", "item", "title", "merged_at", "merged_at_source", "pr", "merge_commit",
    "builder_agent", "builder_user", "reviewer_agent", "reviewer_user",
    "agent_independence", "person_independence", "reviewer_diversity",
    "self_reviewed", "attestations", "security_scans",
)

#: The keys an evidence row may carry its own recorded time under, most specific first.
_STAMP_KEYS = ("recorded_at", "at", "ts")


def missing(reason: str) -> dict:
    """The marker for evidence the box has no record of — never an empty value."""
    return {DATA_MISSING: True, "reason": reason}


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime | None) -> str:
    dt = _aware(dt)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") \
        if dt else ""


def _parse(value) -> datetime | None:
    if isinstance(value, datetime):
        return _aware(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return _aware(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
    except ValueError:
        return None


def recorded_at(row: dict) -> datetime | None:
    """The time an evidence row says it was recorded, or None when it carries none."""
    for key in _STAMP_KEYS:
        when = _parse(row.get(key))
        if when is not None:
            return when
    return None


def after_merge(when: datetime | None, merged_at: datetime | None) -> bool | dict:
    """True when evidence was recorded after the merge, so it cannot have gated it.

    `data_missing` when either time is unrecorded: an unknown order is not "before".
    """
    if merged_at is None:
        return missing("the box recorded no merge time for this change")
    if when is None:
        return missing("the box recorded no time for this evidence")
    return _aware(when) > _aware(merged_at)


# ---- which items merged, and when --------------------------------------------------------

def merge_commit(item: Item) -> str:
    """The merge commit the box recorded: the Merger's receipt, else an owner close's."""
    found = ""
    for e in item.evidence or []:
        if (isinstance(e, dict) and e.get("kind") == "url"
                and str(e.get("detail") or "").startswith(fleet_svc.MERGE_RECEIPT_PREFIX)):
            c = str(e.get("commit") or "").strip()
            if c:
                found = c
    if found:
        return found
    for a in items_svc.valid_attestations(item.evidence or []):
        if items_svc.is_owner_close_merge(a):
            found = str(a.get("commit") or "").strip() or found
    if found:
        return found
    # A pull request merged on GitHub: the commit GitHub named with the `forge:` note.
    return flow_stages.forge_commit(item)


def is_merged(item: Item) -> bool:
    if not item.delivered:
        return False
    if fleet_svc.merge_landed(item):
        return True
    seen = flow_stages.forge_outcome(item)
    return seen is not None and seen[0] == flow_stages.FORGE_MERGED


def _last_merge_wait_end(db: Session, item_id: str) -> datetime | None:
    row = db.scalars(
        select(FlowStage).where(FlowStage.item_id == item_id,
                                FlowStage.stage == flow_stages.WAITING_TO_MERGE,
                                FlowStage.ended_at.is_not(None))
        .order_by(FlowStage.ended_at.desc(), FlowStage.id.desc())).first()
    return _aware(row.ended_at) if row is not None else None


def merge_time(db: Session, item: Item) -> tuple[datetime | None, str]:
    """`(when, source)` the box recorded the merge at; `(None, "")` when it recorded none."""
    seen = flow_stages.forge_outcome(item)
    if seen is not None and seen[0] == flow_stages.FORGE_MERGED:
        return seen[1], SOURCE_GITHUB
    if fleet_svc.merge_landed(item):
        ended = _last_merge_wait_end(db, item.id)
        if ended is not None:
            return ended, SOURCE_FLOW_STAGE
    return None, ""


def merge_times(db: Session, items: list[Item]) -> dict[str, datetime | None]:
    """`{item.id: when}` for every item, same rule as `merge_time`, one FlowStage query.

    Forge notes need no query. Items whose merge landed without a forge note share one
    `waiting_to_merge` read, so a board of thousands does not issue a query per task."""
    out: dict[str, datetime | None] = {}
    need_stage: list[str] = []
    for item in items:
        seen = flow_stages.forge_outcome(item)
        if seen is not None and seen[0] == flow_stages.FORGE_MERGED:
            out[item.id] = seen[1]
        elif fleet_svc.merge_landed(item):
            need_stage.append(item.id)
            out[item.id] = None
        else:
            out[item.id] = None
    if not need_stage:
        return out
    rows = db.scalars(
        select(FlowStage).where(FlowStage.item_id.in_(need_stage),
                                FlowStage.stage == flow_stages.WAITING_TO_MERGE,
                                FlowStage.ended_at.is_not(None))
        .order_by(FlowStage.ended_at.desc(), FlowStage.id.desc())).all()
    seen_ids: set[str] = set()
    for row in rows:
        if row.item_id not in seen_ids:
            out[row.item_id] = _aware(row.ended_at)
            seen_ids.add(row.item_id)
    return out


# ---- one row -----------------------------------------------------------------------------

def _actor(db: Session, agent_id: str | None, role: str, project_id: str | None = None) -> tuple[str | dict, str | dict]:
    """`(agent, user)` for the builder or reviewer, each `data_missing` when unrecorded."""
    if not agent_id:
        return missing(f"no {role} recorded"), missing(f"no {role} recorded")
    user, why = pi.resolve_agent(db, agent_id)
    if user is None:
        return agent_id, missing(why)
    return agent_id, {"user_id": user.id, "name": display_name(db, user, project_id)}


def display_name(db: Session, user, project_id: str | None) -> str:
    """The person's name, or their handle when the name is empty or is an email address —
    the export never shows an email address (GRPH-3131)."""
    name = (user.name or "").strip()
    if name and not _EMAIL.search(name):
        return name
    return handles.project_handle(db, user, project_id)


def scrub_emails(value):
    """`value` with every email-shaped string replaced by `EMAIL_WITHHELD`, recursively."""
    if isinstance(value, str):
        return _EMAIL.sub(EMAIL_WITHHELD, value)
    if isinstance(value, dict):
        return {k: scrub_emails(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_emails(v) for v in value]
    return value


def _diversity(item: Item) -> dict:
    """The newest `reviewer_diversity` predicate a sign-off stored, or `data_missing`."""
    found = None
    for a in items_svc.attestation_receipts(item.evidence or []):
        if a.get("adapter") != items_svc.SIGN_OFF_ADAPTER:
            continue
        for q in a.get("predicates") or []:
            if isinstance(q, dict) and q.get("name") == "reviewer_diversity":
                found = {"passed": q.get("passed") is True, "detail": str(q.get("detail") or ""),
                         "commit": str(a.get("commit") or "")}
    return found or missing("no sign-off recorded a reviewer_diversity predicate")


def _attestations(item: Item, merged_at: datetime | None) -> list[dict] | dict:
    """Every attestation on the item, passed or not, each with its commit, run reference,
    recorded time and whether it was recorded after the merge — or `data_missing` when the
    item holds none, so evidence that is gone never reads as an empty, clean list."""
    out = []
    for a in items_svc.attestation_receipts(item.evidence or []):
        when = recorded_at(a)
        run_ref = str(a.get("run_ref") or "").strip()
        preds = [q for q in a.get("predicates") or [] if isinstance(q, dict)]
        out.append({
            "adapter": str(a.get("adapter") or ""),
            "commit": str(a.get("commit") or "").strip(),
            "run_ref": run_ref or missing("the attestation recorded no run reference"),
            "predicates": [{"name": str(q.get("name") or ""), "passed": q.get("passed") is True,
                            **({"compared": q["compared"]} if "compared" in q else {})}
                           for q in preds],
            "passed": bool(preds) and all(items_svc._predicate_admits(q) for q in preds),
            "recorded_at": _iso(when) if when else missing(
                "the attestation carries no recorded time"),
            "after_merge": after_merge(when, merged_at),
        })
    return out or missing("no attestation is recorded on this change; any it had is gone")


def _same_sha(a: str, b: str) -> bool:
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


def _security_scans(db: Session, project_id: str, commit: str,
                    merged_at: datetime | None) -> list[dict] | dict:
    if not commit:
        return missing("no merge commit recorded, so no scan can be matched to the merged head")
    scans = [s for s in db.scalars(
        select(CodeScan).where(CodeScan.project_id == project_id,
                               CodeScan.category == "security")
        .order_by(CodeScan.scanned_at.asc(), CodeScan.id.asc())).all()
        if _same_sha(s.scanned_sha, commit)]
    if not scans:
        return missing(f"no security scan was recorded at {commit[:12]}")
    findings = scans_svc._findings_by_scan(db, [s.id for s in scans])
    return [{"scan_id": s.id, "scanner": s.scanner_id, "path": s.path,
             "scanned_sha": s.scanned_sha, "scanned_at": _iso(s.scanned_at),
             "recorded_at": _iso(s.scanned_at) if s.scanned_at else missing(
                 "the scan carries no recorded time"),
             "after_merge": after_merge(_aware(s.scanned_at), merged_at),
             "result": scans_svc._stored_result(s), "findings": len(findings.get(s.id, []))}
            for s in scans]


def _read(field: str, fn, *args):
    """`fn(*args)`, or `data_missing` naming the field when its record cannot be read: one
    unreadable field marks that field, never fails the row or the export (GRPH-3129)."""
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001 — any unreadable record becomes data_missing
        return missing(f"the {field} record could not be read ({type(exc).__name__})")


def _not_compared(detail: str) -> dict:
    return {"passed": False, "compared": False, "detail": detail}


def change_row(db: Session, item: Item, merged_at: datetime | None, source: str) -> dict:
    pr = _read("pull request", flow_stages.waited_pr_url, item)
    commit = _read("merge commit", merge_commit, item)
    if not isinstance(commit, str):
        commit_cell, commit = commit, ""
    else:
        commit_cell = commit or missing("no merge commit recorded")
    builder, builder_user = _pair(_read("builder", _actor, db, item.built_by, "builder",
                                              item.project_id))
    reviewer, reviewer_user = _pair(_read("reviewer", _actor, db, item.reviewed_by, "reviewer",
                                                item.project_id))
    who = _read("participation", pi.participation, db, item)
    who = _named(db, who, item.project_id)
    if who.get(DATA_MISSING):
        why = who["reason"]
        who = {"agent_independence": _not_compared(why),
               "person_independence": {"result": f"{DATA_MISSING}: {why}"}}
    agent = who["agent_independence"]
    return {
        "item": item.key,
        "title": item.title,
        "merged_at": _iso(merged_at) if merged_at else missing(
            "the box recorded no merge time for this change"),
        "merged_at_source": source or None,
        "pr": pr or missing("no pull request recorded"),
        "merge_commit": commit_cell,
        "builder": {"agent": builder, "user": builder_user},
        "reviewer": {"agent": reviewer, "user": reviewer_user},
        "agent_independence": who["agent_independence"],
        "person_independence": who["person_independence"],
        "self_reviewed": (not agent["passed"]) if agent["compared"] else missing(f"not compared: {agent['detail']}"),
        "reviewer_diversity": _read("reviewer diversity", _diversity, item),
        "attestations": _read("attestation", _attestations, item, merged_at),
        "security_scans": _read("security scan", _security_scans, db, item.project_id, commit,
                                merged_at),
    }


def _named(db: Session, who: dict, project_id: str | None) -> dict:
    """`participation`'s second person carries `display_name`, not the raw `User.name`."""
    person = (who.get("person_independence") or {}).get("person") if isinstance(who, dict) else None
    if isinstance(person, dict) and person.get("user_id"):
        user = db.get(User, person["user_id"])
        if user is not None:
            person["name"] = display_name(db, user, project_id)
    return who


def _pair(value) -> tuple:
    """`_actor`'s pair, or the same `data_missing` for both halves when it could not be read."""
    return (value, value) if isinstance(value, dict) else value


# ---- the export --------------------------------------------------------------------------

def build(db: Session, project_id: str, start: datetime, end: datetime) -> dict:
    """Every change merged in `[start, end)`, and every merged change with no merge time."""
    start, end = _aware(start), _aware(end)
    if start is None or end is None or end <= start:
        raise ValueError("the range needs a start before its end")
    items = db.scalars(select(Item).where(Item.project_id == project_id,
                                          Item.status == "done")
                       .order_by(Item.number.asc())).all()
    changes: list[tuple[datetime, int, dict]] = []
    unknown: list[dict] = []
    for item in items:
        if not is_merged(item):
            continue
        when, source = merge_time(db, item)
        if when is None:
            unknown.append(change_row(db, item, None, ""))
        elif start <= when < end:
            changes.append((when, item.number, change_row(db, item, when, source)))
    changes.sort(key=lambda t: (t[0], t[1]))
    return scrub_emails({
        "project_id": project_id,
        "range": {"start": _iso(start), "end": _iso(end), "by": "merge time"},
        "notice": NOTICE,
        "changes": [row for _, _, row in changes],
        MERGE_TIME_UNKNOWN: unknown,
    })


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, dict) and value.get(DATA_MISSING):
        return f"{DATA_MISSING}: {value.get('reason', '')}"
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return str(value)


def _user_cell(user) -> str:
    if isinstance(user, dict) and not user.get(DATA_MISSING):
        return str(user.get("name") or "")
    return _cell(user)


def _csv_record(section: str, row: dict) -> list[str]:
    attest = row["attestations"] or missing("no attestation recorded")
    return [
        section, row["item"], row["title"], _cell(row["merged_at"]),
        _cell(row["merged_at_source"]), _cell(row["pr"]), _cell(row["merge_commit"]),
        _cell(row["builder"]["agent"]), _user_cell(row["builder"]["user"]),
        _cell(row["reviewer"]["agent"]), _user_cell(row["reviewer"]["user"]),
        "passed" if row["agent_independence"]["passed"] else (
            "failed" if row["agent_independence"]["compared"]
            else f"not compared: {row['agent_independence']['detail']}"),
        row["person_independence"]["result"],
        _cell(row["reviewer_diversity"]),
        (str(row["self_reviewed"]).lower() if isinstance(row["self_reviewed"], bool)
         else _cell(row["self_reviewed"])),
        _cell(attest),
        _cell(row["security_scans"]),
    ]


def to_csv(export: dict) -> str:
    """The same changes as the JSON, one line each; `section` tells the two sections apart."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    # Two comment lines before the header, written raw: a csv cell holding a comma is quoted,
    # and a quoted cell no longer starts with the `#` a reader skips on.
    buf.write(f"# {export['notice']}\n")
    buf.write(f"# range by merge time: {export['range']['start']} to "
              f"{export['range']['end']}\n")
    w.writerow(CSV_COLUMNS)
    for row in export["changes"]:
        w.writerow(_csv_record("merged", row))
    for row in export[MERGE_TIME_UNKNOWN]:
        w.writerow(_csv_record(MERGE_TIME_UNKNOWN, row))
    return buf.getvalue()
