"""The arbiter's setting (GRPH-3424, GRPH-P163): one for the server, and Follow / On / Off for
each project. `arbiter_is_on` is the one answer to "is the arbiter on for this project"; every
reader uses it and nothing else reads the stored columns."""
# area: fleet
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import ArbiterSetting

MODES = ("follow", "on", "off")
#: The tiers the arbiter may run on (GRPH-3428): the owner's rule, one choice for the server.
ARBITER_TIERS = ("frontier", "s")
#: Harnesses whose child can be limited to the arbiter's tools. A copy of
#: `gbfleet.watcher.ARBITER_GRANT_VENDORS`; `tests/test_arbiter_model.py` fails when they differ.
GRANT_HARNESSES = frozenset({"claude"})
NOT_CHOSEN_RULE = "arbiter.model_not_chosen"
BELOW_FRONTIER_RULE = "arbiter.model_below_frontier"
DEFAULT_MAX_RUNNING = 2
SERVER_ID = "server"


def choices() -> list[dict]:
    """The `harness:model` an admin may choose: the packaged tier map's rows at `frontier` and
    `s`, on a harness that can be limited to the arbiter's tools. Project overrides of the
    tier map do not count: this is one choice for the whole server."""
    from app.services import fleet_matrix

    out, seen = [], set()
    for row in fleet_matrix.ROWS:
        harness, model = str(row["harness"]), str(row.get("model") or "")
        value = f"{harness}:{model}"
        if (row["tier"] in ARBITER_TIERS and harness in GRANT_HARNESSES and model
                and value not in seen):
            seen.add(value)
            out.append({"model": value, "harness": harness, "name": model, "tier": row["tier"]})
    return out


def tier_of(value: str) -> str | None:
    """The packaged tier map's tier for a `harness:model`, or None when it does not place it."""
    from app.services import fleet_matrix

    harness, _, model = (value or "").partition(":")
    tiers = [str(r["tier"]) for r in fleet_matrix.ROWS
             if str(r["harness"]) == harness and str(r.get("model") or "") == model and model]
    for t in ARBITER_TIERS:
        if t in tiers:
            return t
    return tiers[0] if tiers else None


def model_problem(value: str) -> tuple[str, str] | None:
    """Why `value` may not run the arbiter, as (rule id, reason); None when it may."""
    if not (value or "").strip():
        return (NOT_CHOSEN_RULE, "no arbiter model is chosen for the server; a server admin "
                "chooses one at PUT /api/settings/arbiter")
    if value not in {c["model"] for c in choices()}:
        tier = tier_of(value)
        placed = f"the tier map places it at {tier}" if tier else "the tier map does not place it"
        return (BELOW_FRONTIER_RULE, f"{value} cannot run the arbiter: {placed}, and the "
                f"arbiter runs only on a frontier or S model of a harness that can be limited "
                f"to its tools; no other model was used")
    return None


def _row(db: Session) -> ArbiterSetting | None:
    return db.get(ArbiterSetting, SERVER_ID)


def read(db: Session) -> dict:
    row = _row(db)
    if row is None:
        return {"on": False, "model": "", "max_running": DEFAULT_MAX_RUNNING}
    return {"on": bool(row.enabled), "model": row.model or "", "max_running": int(row.max_running)}


def last_failure(db: Session) -> str:
    """Why the last start was refused for its model; empty when none, or once a start worked."""
    row = _row(db)
    return (row.last_failure or "") if row is not None else ""


def set_last_failure(db: Session, reason: str) -> None:
    """Store `reason` (empty clears it) and commit. Used after a refused start rolled back."""
    row = _row(db)
    if row is None:
        if not reason:
            return
        row = ArbiterSetting(id=SERVER_ID, enabled=False, model="", max_running=DEFAULT_MAX_RUNNING)
        db.add(row)
    if (row.last_failure or "") != reason:
        row.last_failure = reason
        db.commit()


def write(db: Session, *, on: bool | None = None, model: str | None = None,
          max_running: int | None = None) -> tuple[dict, dict]:
    """Change the server setting; a field left None stays. Returns (before, after)."""
    before = read(db)
    row = _row(db)
    if row is None:
        row = ArbiterSetting(id=SERVER_ID, enabled=False, model="", max_running=DEFAULT_MAX_RUNNING)
        db.add(row)
    if on is not None:
        row.enabled = bool(on)
    if model is not None:
        row.model = model.strip()
        row.last_failure = ""
    if max_running is not None:
        row.max_running = int(max_running)
    db.commit()
    return before, read(db)


def arbiter_is_on(db: Session, project) -> bool:
    """On for `project`: its own On/Off wins; Follow takes the server setting."""
    mode = project.arbiter_mode
    if mode == "on":
        return True
    if mode == "off":
        return False
    return read(db)["on"]
