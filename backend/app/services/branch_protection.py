"""The `branch_protection` scanner (GRPH-3188, P152 S2): the remote's default branch, read by the box.

The tool is the forge's own REST API (GitHub, https://docs.github.com/rest/branches), read
through the credential the box already uses for that repository — the same holder the CI pull
asks (`ci_pull._github_token`: an installation granted on the project, this box's GitHub App,
or `GITHUB_TOKEN`). The CLI holds no forge credential, so `gban scan` asks the box to run the
read (`POST /api/platform/stack/branch-protection`) and the box writes the record itself: one
row at the repository cell (`.`), scanner id `branch_protection`, category `branch_protection`.

A run makes up to three calls, in order, and is never retried within the run:

1. `GET /repos/{owner}/{name}` — the default branch;
2. `GET /repos/{owner}/{name}/branches/{branch}/protection` — the rules;
3. `GET .../protection/required_signatures` — the signed-commit requirement (only when 2 says
   the branch is protected; an unprotected branch requires nothing).

What each answer records:

- The project has no remote: `not_applicable`.
- A remote on a forge this reader does not speak (not github.com): `incomplete`, naming it.
- No credential, or one without permission (401 on the first call, 403, a 404 that is not
  GitHub's "Branch not protected"): `incomplete`, "no permission" or "no credential".
- A 401 after an earlier call succeeded: `incomplete`, "the forge credential was refused
  partway through the run". The cached token is dropped so the next run mints a new one.
- A 429, or a 403 that is GitHub's rate limit: `incomplete`, "rate limited" — never worded as
  a permission problem.
- A 5xx or no answer at all: `incomplete`, "the forge is unavailable".
- A body that cannot be read: `incomplete`.
- Rules that were read: one finding per requirement that is absent; none is `complete` (clean).

Builder's choices (recorded on the item): the requirements read are a pull request with at
least one approving review before merge, force pushes blocked, deletion blocked, the rules
enforced for administrators, and signed commits. Required status checks are out of scope
(P152 non-goal). An unprotected default branch is one `high` finding for the missing rules and
one `medium` finding for the missing signed-commit requirement.

No token is ever written into a record, a log line, a reason or an error: reasons carry status
codes and exception class names only, and the forge's response body is never quoted.
"""
# area: cloud
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx
from sqlalchemy.orm import Session

from app.models import Project

log = logging.getLogger(__name__)

SCANNER_ID = "branch_protection"
CATEGORY = "branch_protection"
PATH = "."
GITHUB_HOST = "github.com"
API = "https://api.github.com"
TIMEOUT = 15.0
#: GitHub's 404 body for a branch with no protection rules (as opposed to one it hides).
NOT_PROTECTED = "branch not protected"

NO_REMOTE = "the project has no remote"
NO_CREDENTIAL = "no forge credential"
NO_PERMISSION = "no permission"
REFUSED_MIDRUN = "the forge credential was refused partway through the run"
RATE_LIMITED = "rate limited by the forge"
UNAVAILABLE = "the forge is unavailable"
UNREADABLE = "the forge's answer could not be read"


@dataclass
class Result:
    """One read. `result` is a producer result; `reason` says why it is not complete."""

    result: str
    reason: str = ""
    branch: str = ""
    findings: list[dict] = field(default_factory=list)


class _Stop(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _finding(severity: str, summary: str, rule: str) -> dict:
    return {"severity": severity, "summary": summary, "path": PATH, "kind": rule}


def _rate_limited(resp: httpx.Response) -> bool:
    if resp.status_code == 429:
        return True
    if resp.status_code != 403:
        return False
    h = resp.headers
    return h.get("x-ratelimit-remaining") == "0" or "retry-after" in h


def _message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    return str(body.get("message") or "").strip().lower() if isinstance(body, dict) else ""


class _Reader:
    """The run's calls with one token. Counts the answers, so a 401 can say it came mid-run."""

    def __init__(self, owner: str, name: str, token: str,
                 transport: httpx.BaseTransport | None):
        self.base = f"{API}/repos/{owner}/{name}"
        self.client = httpx.Client(transport=transport, timeout=TIMEOUT, headers={
            "Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
            "User-Agent": "graphban-api"})
        self.answered = 0
        self.refused = False

    def get(self, path: str, *, allow_404: bool = False) -> httpx.Response:
        try:
            resp = self.client.get(self.base + path)
        except httpx.HTTPError as exc:
            # Class name only: str(exc) can carry the request, and the request the token.
            raise _Stop(f"{UNAVAILABLE}: no answer ({type(exc).__name__})") from None
        status = resp.status_code
        if status == 401:
            self.refused = True
            if self.answered:
                raise _Stop(f"{REFUSED_MIDRUN} (401)")
            raise _Stop(f"{NO_PERMISSION}: the forge refused the credential (401)")
        if _rate_limited(resp):
            raise _Stop(f"{RATE_LIMITED} ({status})")
        if status >= 500:
            raise _Stop(f"{UNAVAILABLE} ({status})")
        if status == 403:
            raise _Stop(f"{NO_PERMISSION}: the credential cannot read branch protection "
                        "(403; needs repository `Administration: read`)")
        if status == 404 and not allow_404:
            raise _Stop(f"{NO_PERMISSION}: the forge answered 404 (the repository is not "
                        "visible to the credential)")
        if status not in (200, 404):
            raise _Stop(f"{UNREADABLE} ({status})")
        self.answered += 1
        return resp

    def json(self, resp: httpx.Response) -> dict:
        try:
            body = resp.json()
        except ValueError:
            raise _Stop(f"{UNREADABLE} (not JSON)") from None
        if not isinstance(body, dict):
            raise _Stop(f"{UNREADABLE} (not an object)")
        return body


def _enabled(data: dict, key: str) -> bool:
    v = data.get(key)
    return bool(v.get("enabled")) if isinstance(v, dict) else bool(v)


def findings_for(branch: str, protection: dict | None, signatures: bool) -> list[dict]:
    """The absent requirements on `branch`. `protection` None: the branch has no rules."""
    b = f"`{branch}`"
    if protection is None:
        return [
            _finding("high", f"default branch {b} has no protection rules", "protection"),
            _finding("medium", f"default branch {b} does not require signed commits",
                     "signed_commits"),
        ]
    out = []
    reviews = protection.get("required_pull_request_reviews")
    if not isinstance(reviews, dict):
        out.append(_finding("medium", f"default branch {b} does not require a pull request "
                                      "before merge", "pull_request"))
    elif not int(reviews.get("required_approving_review_count") or 0):
        out.append(_finding("medium", f"default branch {b} requires no approving review "
                                      "before merge", "approving_review"))
    if _enabled(protection, "allow_force_pushes"):
        out.append(_finding("high", f"default branch {b} allows force pushes", "force_push"))
    if _enabled(protection, "allow_deletions"):
        out.append(_finding("medium", f"default branch {b} can be deleted", "deletion"))
    if not _enabled(protection, "enforce_admins"):
        out.append(_finding("low", f"default branch {b} rules are not enforced for "
                                   "administrators", "enforce_admins"))
    if not signatures:
        out.append(_finding("medium", f"default branch {b} does not require signed commits",
                            "signed_commits"))
    return out


def _token(db: Session, project_id: str, owner: str, name: str):
    """The box's credential for the repository: `(holder, reason)`; reason set when none."""
    from app.services import ci_pull

    holder = ci_pull._github_token(db, project_id, owner, name)
    if holder.token:
        return holder, ""
    why = holder.problem or "none is configured"
    if why.startswith(ci_pull.PREFIX):
        why = why[len(ci_pull.PREFIX):].lstrip(": ")
    return holder, f"{NO_CREDENTIAL}: {why}"


def read(db: Session, project_id: str, *,
         transport: httpx.BaseTransport | None = None) -> Result:
    """Read the project's default-branch protection. Never raises for a forge answer."""
    from app.services import projects

    project = db.get(Project, project_id)
    remote = projects.normalize_repo_url(project.repo_url if project else None)
    if not remote:
        return Result("not_applicable", NO_REMOTE)
    host, _, rest = remote.partition("/")
    owner, _, name = rest.partition("/")
    if host != GITHUB_HOST:
        return Result("incomplete", f"the remote is on {host}; this reader reads GitHub only")
    if not owner or not name or "/" in name:
        return Result("incomplete", f"the remote {remote!r} is not host/owner/name")
    holder, why = _token(db, project_id, owner, name)
    if why:
        return Result("incomplete", why)
    reader = _Reader(owner, name, holder.token, transport)
    branch = ""
    try:
        branch = str(reader.json(reader.get("")).get("default_branch") or "").strip()
        if not branch:
            raise _Stop(f"{UNREADABLE} (no default branch)")
        enc = httpx.URL(f"/branches/{branch}").raw_path.decode()
        resp = reader.get(f"{enc}/protection", allow_404=True)
        if resp.status_code == 404:
            if _message(resp) != NOT_PROTECTED:
                raise _Stop(f"{NO_PERMISSION}: the forge answered 404 for the rules of "
                            f"`{branch}` (needs repository `Administration: read`)")
            return Result("complete", branch=branch, findings=findings_for(branch, None, False))
        protection = reader.json(resp)
        sig = reader.get(f"{enc}/protection/required_signatures", allow_404=True)
        signatures = sig.status_code == 200 and bool(reader.json(sig).get("enabled"))
        return Result("complete", branch=branch,
                      findings=findings_for(branch, protection, signatures))
    except _Stop as stop:
        if reader.refused:
            from app.services import ci_pull
            ci_pull._forget_holder_token(db, holder)
        log.info("branch protection %s: incomplete (%s)", project_id, stop.reason)
        return Result("incomplete", stop.reason, branch=branch)
    finally:
        reader.client.close()


def scan(db: Session, project_id: str, scanned_sha: str, *, reported_by: str = "",
         transport: httpx.BaseTransport | None = None) -> dict:
    """Read and record one `branch_protection` row at `.`; returns the record and the reason."""
    from app.services import scans as scans_svc

    got = read(db, project_id, transport=transport)
    note = got.reason or (f"default branch `{got.branch}`: "
                          f"{len(got.findings)} requirement(s) absent")
    findings = got.findings
    if got.result == "incomplete" and not findings:
        # The record refuses an incomplete run with no findings: the reason is its one finding.
        findings = [_finding("info", f"branch protection was not read: {got.reason}",
                             "incomplete")]
    rec = scans_svc.record_scan(
        db, project_id=project_id, scanner_id=SCANNER_ID, path=PATH, scanned_sha=scanned_sha,
        category=CATEGORY, findings=findings, result=got.result, note=note,
        reported_by=reported_by)
    return {**rec, "reason": got.reason, "branch": got.branch}
