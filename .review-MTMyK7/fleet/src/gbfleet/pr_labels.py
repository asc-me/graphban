"""Labels a pull request carries from the tasks it carries (GRPH-3487).

`type: fix`, the PRD id (described with the PRD's title) and `area: web`: one label per
distinct value. A fact the task does not record adds no label. A task with
`severity: security` gets its ordinary labels and nothing that says it is a security fix.

Labels never hold up work. Every failure is returned as text for the drain log; nothing
here raises or stops the pull request from opening.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

#: GitHub refuses a label description longer than this.
DESCRIPTION_LIMIT = 100
_COLOR = "ededed"
#: GRPH-3692. `off`, `0`, `false` or `no` turns labels off for a drain.
SETTING = "GBFLEET_PR_LABELS"
#: Seconds a pull request waits after its labels fail; doubled each time, up to the most.
FIRST_WAIT_S = 300.0
MAX_WAIT_S = 3600.0
#: The clock the drains of one machine compare. Tests replace this.
_wall = time.time

Run = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class Label:
    name: str
    description: str = ""


def enabled() -> bool:
    return os.environ.get(SETTING, "").strip().lower() not in ("off", "0", "false", "no")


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
    return _put(run, number, labels)[1]


def _put(run: Run, number: int, labels: list[Label]) -> tuple[list[str], str]:
    """`apply`, also saying which names are now on the pull request."""
    if not labels or not number:
        return [], ""
    on: list[str] = []
    try:
        known, why = _existing(run)
        if why:
            return [], _missing(labels, f"could not read the repository's labels: {why}")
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
                return [], _missing(labels, _fail(done))
            on = [lb.name for lb in usable]
        if failed:
            return on, "labels missing: " + "; ".join(f"{n} ({w})" for n, w in failed.items())
    except (OSError, subprocess.SubprocessError) as exc:
        return on, _missing(labels, f"gh could not run: {exc}")
    return on, ""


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
    read, unread, late, refused = _read_tasks(client, ids, cache=cache, fetch_titles=fetch_titles,
                                              deadline=deadline, now=now)
    if refused:
        return [], f"labels missing: {', '.join(ids)} ({refused})"
    missing = _unread_words(unread, late)
    note = ""
    if missing:
        note = "labels missing: " + ", ".join(missing) + " (task could not be read)"
    return [task for _, task in read], note


def _unread_words(unread: list[tuple[str, str]], late: list[str]) -> list[str]:
    """`GRPH-2 (timeout)` for each task not read, in the order the ids were named."""
    return [f"{item} ({why})" for item, why in unread] + [f"{item} (pass time limit)" for item in late]


def _read_tasks(client: object, ids: list[str], *, cache: dict | None, fetch_titles: bool,
                deadline: float | None, now: Callable[[], float] | None
                ) -> tuple[list[tuple[str, dict]], list[tuple[str, str]], list[str], str]:
    """`(read, unread, late, refused)` for the task ids `ids`.

    `read` is `(id as named, task)`. `unread` is `(id, why)` for a read that failed.
    `late` is the ids not asked for because the pass's time was up. `refused` is set,
    and nothing is read, when this client cannot read tasks at all.
    """
    allowed = getattr(client, "allowed", frozenset()) or frozenset()
    if client is None or "get_item_details" not in allowed:
        return [], [], [], ("no client to read the tasks" if client is None
                            else "this credential may not call get_item_details")
    clock = now or time.monotonic
    store = cache if cache is not None else {}
    titles: dict[str, str] = store.setdefault("_prd_titles", {})
    read: list[tuple[str, dict]] = []
    unread: list[tuple[str, str]] = []
    late: list[str] = []
    for item in ids:
        if item in store and item != "_prd_titles":
            held = store[item]
            if held is None:
                unread.append((item, "cached unread"))
                continue
            task = dict(held)
        elif deadline is not None and clock() >= deadline:
            late.append(item)
            continue
        else:
            try:
                task = dict(client.call("get_item_details", id=item) or {})  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001  # nosec B112 - a label is never worth a failed wave
                store[item] = None
                unread.append((item, str(exc)))
                continue
            if not task:
                store[item] = None
                unread.append((item, "empty"))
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
        read.append((item, task))
    return read, unread, late, ""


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

    It also holds what this drain put on since the listing was read (`applied`), under
    the listing's `version`: the listing is not read again after a change, so without it
    the same change would be sent on every pass. And `prefixes`, the id prefixes of this
    project's tasks as the passes meet them.
    """
    clock = now or time.monotonic
    held = state if state is not None else {}
    cache: dict = held.setdefault("cache", {})
    version = held.get("version", "")
    held["applied"] = {number: entry for number, entry in (held.get("applied") or {}).items()
                       if entry.get("version") == version}
    held.setdefault("prefixes", set())
    listing = list(rows)
    open_numbers = {row.get("number") for row in listing if isinstance(row, dict)}
    held["waits"] = {number: wait for number, wait in (held.get("waits") or {}).items()
                     if number in open_numbers}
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
            note = _one(run, client, row, project, cache=cache, deadline=deadline, now=clock,
                        held=held)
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


def root() -> Path:
    """Where the drains of one machine share label passes. Tests replace this."""
    from .client import gban_home

    return gban_home() / "pr-labels"


def _read_shared(path: Path) -> dict:
    """The stored pass, or {} when it is missing or damaged."""
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
        return {"owner": str(got["owner"]), "at": float(got["at"]),
                "applied": {int(n): {"version": e["version"], "seen": list(e["seen"]),
                                     "now": list(e["now"])}
                            for n, e in got["applied"].items()},
                "waits": {int(n): {"sig": str(w["sig"]), "until": float(w["until"]),
                                   "delay": float(w["delay"])}
                          for n, w in got["waits"].items()},
                "prefixes": {str(x) for x in got["prefixes"]}}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


@contextmanager
def shared(repository: str, state: dict, lease_s: float) -> Iterator[bool]:
    """One drain of this machine does the label pass for a repository (GRPH-3692).

    `repository` names what is shared: the remote, the server and the project. Yields False
    when another drain is doing the pass, or did one less than `lease_s` seconds ago: this
    one then reads and writes nothing. Otherwise `state` gets what the last pass left, and
    what this pass leaves is stored. A store that cannot be used yields True: the drain
    works alone.
    """
    from .hostos import AlreadyLocked, lock_exclusive

    owner = state.setdefault("owner", uuid.uuid4().hex)
    path = root() / (hashlib.sha256(repository.encode("utf-8")).hexdigest()[:32] + ".json")
    fd = -1
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        lock_exclusive(fd)
    except AlreadyLocked:
        os.close(fd)
        yield False
        return
    except OSError:
        if fd >= 0:
            os.close(fd)
        yield True
        return
    try:
        got = _read_shared(path)
        if got and got["owner"] != owner and 0 <= _wall() - got["at"] < lease_s:
            yield False
            return
        if got:
            state.update(applied=got["applied"], waits=got["waits"], prefixes=got["prefixes"])
        try:
            yield True
        finally:
            try:
                path.write_text(json.dumps({
                    "owner": owner, "at": _wall(), "applied": state.get("applied") or {},
                    "waits": state.get("waits") or {},
                    "prefixes": sorted(state.get("prefixes") or ())}), encoding="utf-8")
            except OSError:
                pass
    finally:
        os.close(fd)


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


def _prefix(key: str) -> str:
    return key.split("-")[0] if "-" in key else ""


def _believed(held: dict, number: int, listed: list[str]) -> list[str]:
    """The labels pull request `number` has: the listing's, or what this drain left on it
    when it changed them after that listing was read."""
    entry = held["applied"].get(number)
    if entry is None:
        return listed
    if entry["seen"] != sorted(listed):
        del held["applied"][number]  # the listing moved: it says what is there now
        return listed
    return list(entry["now"])


def _one(run: Run, client: object, row: dict, project: str, *,
         cache: dict, deadline: float | None, now: Callable[[], float], held: dict) -> str:
    if not isinstance(row, dict) or type(row.get("number")) is not int:
        return ""
    listed = label_names(row)
    ids = named_items(row)
    if listed is None or not ids:
        return ""
    number = row["number"]
    current = _believed(held, number, listed)
    read, unread, late, _refused = _read_tasks(client, ids, cache=cache, fetch_titles=False,
                                               deadline=deadline, now=now)
    own = [(item, task) for item, task in read
           if not project or _text(task.get("project_id")) in ("", project)]
    if not own:
        return ""  # names no task of this project (or none that can be read): left alone
    # Another project's task, read: its drain may keep `type:` and `area:` labels here too.
    shared = len(own) < len(read)
    prefixes: set[str] = held["prefixes"]
    for item, task in own:
        prefixes.update(x for x in (_prefix(item), _prefix(_text(task.get("id"))),
                                    _prefix(_text(task.get("prd_id")))) if x)
    # `UTF-8` in a title, or another project's id this key cannot read, is not a task of
    # this project that went unread: only an id with this project's prefix counts.
    missing = _unread_words([(item, why) for item, why in unread if _prefix(item) in prefixes],
                            late)
    wanted = labels_for([task for _, task in own])
    names = {lb.name.lower() for lb in wanted}
    have = {c.lower() for c in current}
    add = [lb for lb in wanted if lb.name.lower() not in have]
    # A partial read cannot name every wanted label, so dropping from it would delete
    # the unread task's labels and the next pass would put them back.
    drop: list[str] = []
    if not missing:
        for name in current:
            if name.lower() in names or not managed(name, prefixes):
                continue
            if shared and name.startswith(("type: ", "area: ")):
                continue
            drop.append(name)
    problems: list[str] = []
    if missing:
        problems.append("labels missing: " + ", ".join(missing) + " (task could not be read)")
    if not add and not drop:
        if not missing:
            held["waits"].pop(number, None)
        return "; ".join(problems)
    # GRPH-3692. After a failure these labels wait. A changed task or a new push changes
    # `sig`, and is tried at once.
    sig = json.dumps([str(row.get("headRefOid") or ""), sorted(names)])
    wait = held["waits"].get(number)
    if wait and wait["sig"] != sig:
        wait = None
    if wait and _wall() < wait["until"]:
        return "; ".join(problems)
    unread_count = len(problems)
    if add:
        add = _prd_titles_for(client, add, cache)
    gone: list[str] = []
    on: list[str] = []
    try:
        for name in drop:
            why = _delete(run, number, name)
            if why:
                problems.append(f"labels not removed: {name} ({why})")
            else:
                gone.append(name)
        on, said = _put(run, number, add)
        if said:
            problems.append(said)
    except (OSError, subprocess.SubprocessError) as exc:
        problems.append(f"labels not changed (gh could not run: {exc})")
    failures = problems[unread_count:]
    # A spent allowance is already held back by the rate gate, which calls nothing until
    # the reset; a wait here would only delay the label past it.
    if failures and not all("rate limit" in f.lower() for f in failures):
        delay = min(wait["delay"] * 2, MAX_WAIT_S) if wait else FIRST_WAIT_S
        held["waits"][number] = {"sig": sig, "until": _wall() + delay, "delay": delay}
    else:
        held["waits"].pop(number, None)
    if gone or on:
        held["applied"][number] = {
            "version": held.get("version", ""), "seen": sorted(listed),
            "now": [c for c in current if c not in gone] + on}
    return "; ".join(problems)
