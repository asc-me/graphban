"""Outside review (GRPH-P149): hand Graphban a pull request, get one item in `review`.

`request_review` is the one call an outside agent makes. It reads the pull request's changed
files from GitHub, files one item in `review` carrying the PR address, the files and the
acceptance points, and returns it. A reviewer seat then picks it up like any other review.
"""
from __future__ import annotations

import re
from typing import Callable

import httpx
from sqlalchemy.orm import Session

from app import errors
from app.services import items as items_svc

_PR = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)/?$")
_PAGE = 100
_MAX_PAGES = 30  # GitHub lists at most 3000 files of a pull request


def parse_pr(address: str) -> tuple[str, str, int]:
    m = _PR.match((address or "").strip())
    if not m:
        raise errors.Refused(
            422, "pr must be a GitHub pull request address, https://github.com/<owner>/<repo>/pull/<n>",
            rule_id="outside_review.request_refused",
            hint="send the pull request's web address")
    return m.group(1), m.group(2), int(m.group(3))


def fetch_changed_files(db: Session, project_id: str, owner: str, repo: str, number: int) -> list[str]:
    """The pull request's changed paths, or a refusal naming why GitHub could not be read."""
    from app.services import ci_pull

    holder = ci_pull._github_token(db, project_id, owner, repo)
    if not holder.token:
        raise errors.Refused(422, holder.problem or "no GitHub token for this repository",
                             rule_id="outside_review.request_refused")
    paths: list[str] = []
    for page in range(1, _MAX_PAGES + 1):
        url = (f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}/files"
               f"?per_page={_PAGE}&page={page}")
        try:
            resp = httpx.get(url, headers=ci_pull._headers(holder.token), timeout=20.0)
        except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
            raise errors.Refused(502, f"could not read the pull request: {type(exc).__name__}",
                                 rule_id="outside_review.request_refused")
        if resp.status_code != 200:
            raise errors.Refused(
                422, f"could not read the pull request: GitHub answered {resp.status_code}",
                rule_id="outside_review.request_refused")
        batch = resp.json()
        paths.extend(str(f.get("filename")) for f in batch if f.get("filename"))
        if len(batch) < _PAGE:
            break
    return paths


def request_review(
    db: Session, *, project_id: str, pr: str, acceptance: list[str], submitted_by: str | None = None,
    title: str | None = None, fetch: Callable[[str, str, int], list[str]] | None = None,
):
    """File one item in `review` for the pull request `pr`, with `acceptance` points."""
    owner, repo, number = parse_pr(pr)
    points = [str(a).strip() for a in (acceptance or []) if str(a).strip()]
    if not points:
        raise errors.Refused(422, "acceptance needs at least one point",
                             rule_id="outside_review.request_refused",
                             hint="send the points a reviewer should check")
    files = fetch(owner, repo, number) if fetch else fetch_changed_files(
        db, project_id, owner, repo, number)
    body = (f"Outside review of {pr}\n\n## Acceptance\n"
            + "\n".join(f"- {p}" for p in points)
            + "\n\n## Changed files\n" + "\n".join(f"- {f}" for f in files))
    item = items_svc.create_item(
        db, title=title or f"Review {owner}/{repo}#{number}", description=body,
        status="review", project_id=project_id, touchpoints=files, tags=["outside-review"],
        agent_create=True, submitted_by=submitted_by, kind="feature",
        reporter={"name": "Agent", "handle": "mcp", "avatar": "#a78bfa"},
    )
    item.github_url = pr
    item.pr = {"url": pr, "files": files}
    db.commit()
    return item
