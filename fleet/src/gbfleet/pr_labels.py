"""Labels a pull request carries from the tasks it carries (GRPH-3487).

`type: fix`, the PRD id (described with the PRD's title) and `area: web`: one label per
distinct value. A fact the task does not record adds no label. A task with
`severity: security` gets its ordinary labels and nothing that says it is a security fix.

Labels never hold up work. Every failure is returned as text for the drain log; nothing
here raises or stops the pull request from opening.
"""
from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass

#: GitHub refuses a label description longer than this.
DESCRIPTION_LIMIT = 100
_COLOR = "ededed"

Run = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class Label:
    name: str
    description: str = ""


def _text(value: object) -> str:
    return str(value).strip() if isinstance(value, (str, int)) else ""


def shorten(text: str, limit: int = DESCRIPTION_LIMIT) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _reveals_security(text: str) -> bool:
    return "secur" in text.lower()


def labels_for(tasks: Iterable[dict]) -> list[Label]:
    """One label per distinct type, PRD and area across `tasks`, in first-seen order.

    A task may carry `prd_title` for the PRD's description.
    """
    found: dict[str, Label] = {}
    for task in tasks:
        if not isinstance(task, dict):
            continue
        secret = _text(task.get("severity")).lower() == "security"
        kind = _text(task.get("kind"))
        if kind:
            found.setdefault(f"type: {kind}", Label(f"type: {kind}"))
        prd = _text(task.get("prd_id"))
        if prd and not (secret and _reveals_security(prd)):
            title = _text(task.get("prd_title"))
            if secret and _reveals_security(title):
                title = ""
            if prd not in found or (title and not found[prd].description):
                found[prd] = Label(prd, shorten(title))
        area = _text(task.get("area"))
        if area and not (secret and _reveals_security(area)):
            found.setdefault(f"area: {area}", Label(f"area: {area}"))
    return list(found.values())


def _fail(done: subprocess.CompletedProcess) -> str:
    lines = ((done.stderr or done.stdout or "").strip().splitlines())
    return (lines[-1][:160] if lines else f"exit {done.returncode}")


def _existing(run: Run) -> tuple[set[str], str]:
    done = run("api", "--paginate", "--slurp", "repos/{owner}/{repo}/labels?per_page=100")
    if done.returncode != 0:
        return set(), _fail(done)
    try:
        pages = json.loads(done.stdout or "[]")
    except ValueError:
        return set(), "the label list was not readable"
    names: set[str] = set()
    for page in pages if isinstance(pages, list) else []:
        for row in page if isinstance(page, list) else [page]:
            if isinstance(row, dict) and row.get("name"):
                names.add(str(row["name"]).lower())
    return names, ""


def apply(run: Run, number: int, labels: list[Label]) -> str:
    """Create the missing labels once and put all of them on pull request `number`.

    `run` is `gh` for the repository. Returns "" when every label is on, otherwise a
    sentence naming the labels that are not and why.
    """
    if not labels or not number:
        return ""
    try:
        known, why = _existing(run)
        if why:
            return _missing(labels, f"could not read the repository's labels: {why}")
        failed: dict[str, str] = {}
        for label in labels:
            if label.name.lower() in known:
                continue
            args = ["api", "-X", "POST", "repos/{owner}/{repo}/labels",
                    "-f", f"name={label.name}", "-f", f"color={_COLOR}"]
            if label.description:
                args += ["-f", f"description={label.description}"]
            done = run(*args)
            if done.returncode != 0:
                failed[label.name] = _fail(done)
        usable = [lb for lb in labels if lb.name not in failed]
        if usable:
            args = ["api", "-X", "POST", f"repos/{{owner}}/{{repo}}/issues/{number}/labels"]
            for label in usable:
                args += ["-f", f"labels[]={label.name}"]
            done = run(*args)
            if done.returncode != 0:
                return _missing(labels, _fail(done))
        if failed:
            return "labels missing: " + "; ".join(f"{n} ({w})" for n, w in failed.items())
    except (OSError, subprocess.SubprocessError) as exc:
        return _missing(labels, f"gh could not run: {exc}")
    return ""


def _missing(labels: list[Label], why: str) -> str:
    return "labels missing: " + ", ".join(lb.name for lb in labels) + f" ({why})"


def tasks_for(client: object, items: Iterable[str]) -> list[dict]:
    """The tasks `items` name, read from the server, each with its PRD's title.

    A task or PRD that cannot be read adds nothing: labels never hold up work.
    """
    allowed = getattr(client, "allowed", frozenset()) or frozenset()
    if client is None or "get_item_details" not in allowed:
        return []
    out: list[dict] = []
    titles: dict[str, str] = {}
    for item in items:
        try:
            task = dict(client.call("get_item_details", id=item) or {})  # type: ignore[attr-defined]
            prd = _text(task.get("prd_id"))
            if prd and "get_prd" in allowed and "prd_title" not in task:
                if prd not in titles:
                    got = client.call("get_prd", prd_id=prd) or {}  # type: ignore[attr-defined]
                    titles[prd] = _text(got.get("title"))
                task["prd_title"] = titles[prd]
            out.append(task)
        except Exception:  # noqa: BLE001  # nosec B112 - a label is never worth a failed wave
            continue
    return out
