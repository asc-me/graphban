"""`/api/machines` — reports from `gban setup` / `gban doctor` and Settings → Machines (GRPH-1442)."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.security import authz
from app.security.deps import get_current_user
from app.services import machines as svc

router = APIRouter(prefix="/machines", tags=["machines"])


class LineIn(BaseModel):
    status: str
    name: str = ""
    detail: str = ""


class HarnessIn(BaseModel):
    """One harness as `gban` sees it (GRPH-P106 Detection, GRPH-2760). A bare name (older
    CLIs) still reads as installed with nothing probed. `not_installed` is a roster
    harness that is not on PATH. The display fields are what the card renders; an older
    report that omits them leaves them blank rather than inventing a vendor line."""
    name: str
    installed: bool = True
    version: str = ""
    state: Literal["available", "not_signed_in", "bridge_not_running", "error", "not_probed",
                   "not_tested", "not_installed"] = "not_probed"
    # When this probe or test ran. Empty is not a test: the server does not stamp "now",
    # because a result that arrives late would otherwise read as fresh (GRPH-2761).
    tested_at: str = ""
    detail: str = ""
    display_name: str = ""
    vendor: str = ""
    install: str = ""
    sign_in: str = ""


class RosterIn(BaseModel):
    """Which copy of the harness list this report used (GRPH-2760)."""
    model_config = ConfigDict(extra="ignore")
    source: str = ""
    version: str = ""
    note: str = ""


class RepoIn(BaseModel):
    """The checkout `gban setup` / `gban adopt` wired (GRPH-2692): absolute path and remote."""
    model_config = ConfigDict(extra="forbid")
    path: str = ""
    remote: str = ""


class ReportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    machine_id: str
    label: str = ""
    os: str = ""
    gban_version: str = ""
    gbfleet_version: str = ""
    harnesses: list[HarnessIn | str] = Field(default_factory=list)
    project: str = ""
    lines: list[LineIn]
    repo: RepoIn | None = None
    # Which roster the harness list came from (GRPH-2760). Absent on an older gban.
    roster: RosterIn | None = None
    # The bridge token from `harness.json` (GRPH-2084). Kept, encrypted, only from a same-host
    # report; never echoed back.
    bridge_token: str = ""
    # `gban harness test` (GRPH-2762). The harness rows are stored; doctor state and
    # FAIL lines are left as the last doctor set them. Absent on a doctor report.
    harness_only: bool = False


@router.post("/report")
def post_report(body: ReportIn, request: Request, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    if body.project:
        authz.require_readable(db, user.id, body.project)
    harnesses = [h if isinstance(h, str) else h.model_dump() for h in body.harnesses]
    try:
        m = svc.report(db, user, **{**body.model_dump(), "harnesses": harnesses,
                                    "lines": [l.model_dump() for l in body.lines]},
                       same_host=svc.is_same_host(request))
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return svc.view(m)


@router.get("")
def list_machines(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return svc.list_for(db, user)


@router.get("/repos")
def project_repos(project_id: str, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    """The project page's connected repositories (GRPH-2692): per repository on the project's
    list, the machines whose `gban setup` / `gban adopt` reported it and when; a listed one no
    machine reported reads `connected: false` with the command that connects it."""
    authz.require_readable(db, user.id, project_id)
    try:
        return svc.project_repos(db, project_id)
    except LookupError:
        raise HTTPException(404, "no such project") from None


@router.get("/harnesses")
def list_harnesses(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """What AI settings and the wizard may offer: per harness, its state across this user's
    machines that are the server's own host. Selectable only when `available`."""
    return svc.harness_offer(db, user)


@router.post("/harnesses/{name}/use")
def use_harness(name: str, project_id: str, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    """One click: point `project_id`'s chat at harness `name` through the bridge token this
    server holds from a same-host `gban` report (GRPH-2084). 422 when the harness is not
    `available` or no token is held (the client falls back to pasting it)."""
    authz.require_writable(db, user.id, project_id)
    try:
        cred = svc.use_harness(db, user, project_id, name)
    except svc.NoBridgeToken as e:
        raise HTTPException(422, str(e)) from None
    except LookupError:
        raise HTTPException(404, "no such project") from None
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return {"project_id": project_id, "credential_id": cred.id, "state": cred.state}


@router.post("/{machine_row_id}/harnesses/{name}/test")
def test_machine_harness(machine_row_id: str, name: str, db: Session = Depends(get_db),
                         user: User = Depends(get_current_user)):
    """Run this harness's test through the machine's bridge (GRPH-2763).

    Same host and a held token: the box calls the bridge and stores the reply, with the
    time the test ran and the time it was received. Anything else — including a connection
    the bridge refuses — returns `reachable: false` and `gban harness test <name>` without
    replacing the last result. Silence for 35s is stored as `error` with detail
    "no reply from the machine". 404 when the machine is not the caller's or the harness
    is not on its report."""
    try:
        return svc.test_harness(db, user, machine_row_id, name)
    except LookupError:
        raise HTTPException(404, "machine or harness not found") from None


@router.delete("/{machine_row_id}", status_code=204)
def remove_machine(machine_row_id: str, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    if not svc.remove(db, user, machine_row_id):
        raise HTTPException(404, "machine not found")
