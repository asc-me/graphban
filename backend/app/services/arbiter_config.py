"""The arbiter's setting (GRPH-3424, GRPH-P163): one for the server, and Follow / On / Off for
each project. `arbiter_is_on` is the one answer to "is the arbiter on for this project"; every
reader uses it and nothing else reads the stored columns."""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import ArbiterSetting

MODES = ("follow", "on", "off")
DEFAULT_MAX_RUNNING = 2
SERVER_ID = "server"


def _row(db: Session) -> ArbiterSetting | None:
    return db.get(ArbiterSetting, SERVER_ID)


def read(db: Session) -> dict:
    row = _row(db)
    if row is None:
        return {"on": False, "model": "", "max_running": DEFAULT_MAX_RUNNING}
    return {"on": bool(row.enabled), "model": row.model or "", "max_running": int(row.max_running)}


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
