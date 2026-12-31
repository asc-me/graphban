"""Labels a pull request carries from the tasks it carries (GRPH-3487).

`type: fix`, the PRD id (described with the PRD's title) and `area: web`: one label per
distinct value. A fact the task does not record adds no label. A task with
`severity: security` gets its ordinary labels and nothing that says it is a security fix.

Labels never hold up work. Every failure is returned as text for the drain log; nothing
here raises or stops the pull request from opening.
"""
from __future__ import annotations

import re
import subprocess
import time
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
    # gh 2.46 (ms-s1-ubt, ubuntu-srv) has --paginate and --jq, and not --slurp.
    # --paginate with --jq writes one name per line across every page.
    done = run("api", "--paginate", "repos/{owner}/{repo}/labels?per_page=100",
               "--jq", ".[].name")
    if done.returncode != 0:
        return set(), _fail(done)
    names = {line.strip().lower() for line in (done.stdout or "").splitlines() if line.strip()}
    return names, ""


def _already_exists(done: subprocess.CompletedProcess) -> bool:
    text = f"{done.stderr or ''} {done.stdout or ''}".lower()
    return "already exists" in text or "already_exists" in text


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
            if done.returncode != 0 and not _already_exists(done):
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


def tasks_for(client: object, items: Iterable[str], *,
              cache: dict | None = None, fetch_titles: bool = True,
              deadline: float | None = None, now: Callable[[], float] | None = None
              ) -> tuple[list[dict], str]:
    """The tasks `items` name, read from the server, each with its PRD's title.

    Returns `(tasks, note)`. `note` is "" when every named task was read. A client
    that may not call `get_item_details`, or a task that cannot be read, still
    returns the tasks that were read and a note naming what is missing and why:
    labels never hold up work, and the drain log has to say so.

    `cache` is one pass's reads: each task id is fetched at most once. `fetch_titles`
    is for opening a pull request, where the PRD label is about to be created. A
    keep-current pass reads a title only when that label has to be created.
    """
    ids = [str(item) for item in items if item]
    if not ids:
        return [], ""
    allowed = getattr(client, "allowed", frozenset()) or frozenset()
    if client is None or "get_item_details" not in allowed:
        why = ("no client to read the tasks" if client is None
               else "this credential may not call get_item_details")
        return [], f"labels missing: {', '.join(ids)} ({why})"
    clock = now or time.monotonic
    store = cache if cache is not None else {}
    titles: dict[str, str] = store.setdefault("_prd_titles", {})
    out: list[dict] = []
    unread: list[str] = []
    for item in ids:
        if deadline is not None and clock() >= deadline:
            unread.append(f"{item} (pass time limit)")
            continue
        if item in store and item != "_prd_titles":
            held = store[item]
            if held is None:
                unread.append(f"{item} (cached unread)")
                continue
            task = dict(held)
        else:
            try:
                task = dict(client.call("get_item_details", id=item) or {})  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001  # nosec B112 - a label is never worth a failed wave
                store[item] = None
                unread.append(f"{item} ({exc})")
                continue
            if not task:
                store[item] = None
                unread.append(f"{item} (empty)")
                continue
            store[item] = dict(task)
        prd = _text(task.get("prd_id"))
        if fetch_titles and prd and "get_prd" in allowed and "prd_title" not in task:
            try:
                if prd not in titles:
                    got = client.call("get_prd", prd_id=prd) or {}  # type: ignore[attr-defined]
                    titles[prd] = _text(got.get("title"))
                task["prd_title"] = titles[prd]
            except Exception:  # noqa: BLE001  # nosec B110 - the id still labels; the title is optional
                pass
        out.append(task)
    note = ""
    if unread:
        note = "labels missing: " + ", ".join(unread) + " (task could not be read)"
    return out, note


# --- keeping labels current on every open pull request (GRPH-3488) -------------------

_ITEM = re.compile(r"(?<![A-Za-z0-9_-])([A-Z][A-Z0-9]{0,9})-(\d+)(?![A-Za-z0-9_])")
_PRD = re.compile(r"^([A-Z][A-Z0-9]{0,9})-P\d+$")


def named_items(row: dict) -> list[str]:
    """Task ids a pull request names: its `Items:`/`Attests:` lines, else its title, else its body."""
    body = str(row.get("body") or "")
    lines = [ln for ln in body.splitlines() if ln.startswith(("Items:", "Attests:"))]
    for text in ("\n".join(lines), str(row.get("title") or ""), body):
        found = [f"{p}-{n}" for p, n in _ITEM.findall(text)]
        if found:
            return list(dict.fromkeys(found))
    return []


def managed(name: str, prefixes: set[str]) -> bool:
    """A label of the three forms gbfleet writes: `type: x`, `area: x`, a PRD id of this project."""
    if name.startswith(("type: ", "area: ")):
        return True
    m = _PRD.match(name)
    return bool(m) and m.group(1) in prefixes


def label_names(row: dict) -> list[str] | None:
    """The label names a listing row carries, or None when the row does not say."""
    labels = row.get("labels")
    if not isinstance(labels, list):
        return None
    return [x if isinstance(x, str) else str((x or {}).get("name") or "") for x in labels]


def _segment(name: str) -> str:
    """Percent-encode a label name for one `gh api` path segment.

    Unreserved characters (RFC 3986) stay as themselves; `type: fix` becomes
    `type%3A%20fix`. Written out here because this module is not a network door and
    may not import the library that has the encoder (`fleet/tests/test_client.py`).
    """
    return "".join(
        chr(byte) if (48 <= byte <= 57 or 65 <= byte <= 90 or 97 <= byte <= 122
                      or byte in b"-._~") else f"%{byte:02X}"
        for byte in name.encode("utf-8"))


def _delete(run: Run, number: int, name: str) -> str:
    done = run("api", "-X", "DELETE",
               f"repos/{{owner}}/{{repo}}/issues/{number}/labels/{_segment(name)}")
    if done.returncode != 0 and "not found" not in f"{done.stderr} {done.stdout}".lower():
        return _fail(done)
    return ""


def reconcile(run: Run, client: object, rows: Iterable[dict], project: str = "",
              *, state: dict | None = None, deadline: float | None = None,
              now: Callable[[], float] | None = None) -> list[str]:
    """Make each open pull request's labels match the tasks it names. Returns log lines.

    Works from the listing the pass already read: GitHub is called only for a row whose
    managed labels differ from the wanted ones. A row that names no task of this project,
    or whose labels the listing did not carry, is left alone. Nothing here raises.

    `state` is one drain's memory across passes: task reads already made this pass, and
    the row to resume from when `deadline` stops the pass early. Each task is read at
    most once per pass. A PRD title is read only when its label has to be created.
    """
    clock = now or time.monotonic
    held = state if state is not None else {}
    cache: dict = held.setdefault("cache", {})
    listing = list(rows)
    start = int(held.get("cursor") or 0)
    if start < 0 or start >= len(listing):
        start = 0
    notes: list[str] = []
    finished = True
    for i, row in enumerate(listing):
        if i < start:
            continue
        if deadline is not None and clock() >= deadline:
            held["cursor"] = i
            finished = False
            break
        try:
            note = _one(run, client, row, project, cache=cache, deadline=deadline, now=clock)
        except Exception as exc:  # noqa: BLE001  # nosec B112 - a label never stops the drain
            note = f"labels not checked ({exc})"
        if note:
            notes.append(f"{row.get('url') or row.get('number')} {note}")
    else:
        held["cursor"] = 0
    held["done"] = finished
    if finished:
        held["cache"] = {}
    return notes


def _prd_titles_for(client: object, labels: list[Label], cache: dict) -> list[Label]:
    """Fill a PRD label's description, reading each PRD at most once in this pass."""
    allowed = getattr(client, "allowed", frozenset()) or frozenset()
    if client is None or "get_prd" not in allowed:
        return labels
    titles: dict[str, str] = cache.setdefault("_prd_titles", {})
    out: list[Label] = []
    for label in labels:
        if not _PRD.match(label.name) or label.description:
            out.append(label)
            continue
        if label.name not in titles:
            try:
                got = client.call("get_prd", prd_id=label.name) or {}  # type: ignore[attr-defined]
                titles[label.name] = _text(got.get("title"))
            except Exception:  # noqa: BLE001  # nosec B110 - the id still labels; the title is optional
                titles[label.name] = ""
        out.append(Label(label.name, shorten(titles[label.name])))
    return out


def _one(run: Run, client: object, row: dict, project: str, *,
         cache: dict, deadline: float | None, now: Callable[[], float]) -> str:
    if not isinstance(row, dict) or type(row.get("number")) is not int:
        return ""
    current = label_names(row)
    ids = named_items(row)
    if current is None or not ids:
        return ""
    tasks, note = tasks_for(client, ids, cache=cache, fetch_titles=False,
                            deadline=deadline, now=now)
    unread = bool(note)
    if project:
        tasks = [t for t in tasks if not _text(t.get("project_id")) or _text(t.get("project_id")) == project]
    if not tasks:
        return ""  # names no task of this project (or none that can be read): left alone
    prefixes = {i.split("-")[0] for i in ids}
    wanted = labels_for(tasks)
    names = {lb.name.lower() for lb in wanted}
    have = {c.lower() for c in current}
    add = [lb for lb in wanted if lb.name.lower() not in have]
    # A partial read cannot name every wanted label, so dropping from it would delete
    # the unread task's labels and the next pass would put them back.
    drop = ([] if unread else
            [c for c in current if managed(c, prefixes) and c.lower() not in names])
    problems: list[str] = []
    if note:
        problems.append(note)
    if not add and not drop:
        return "; ".join(problems)
    if add:
        add = _prd_titles_for(client, add, cache)
    number = row["number"]
    try:
        for name in drop:
            why = _delete(run, number, name)
            if why:
                problems.append(f"labels not removed: {name} ({why})")
        said = apply(run, number, add)
        if said:
            problems.append(said)
    except (OSError, subprocess.SubprocessError) as exc:
        problems.append(f"labels not changed (gh could not run: {exc})")
    return "; ".join(problems)
