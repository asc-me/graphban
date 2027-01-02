"""The app's list of pages a release story may send a reader to (GRPH-3769).

`app_pages.json` is the list: each page is a path under the project (or `settings/...`), with the
roles that may use it when not everyone can, and `hosted_only` / `self_host_only` for a page that
exists on one kind of server. The web page reads the same file. `check_try_it` is what the
release build calls: an unknown place fails the check.
"""
from __future__ import annotations

import json
from pathlib import Path

PAGES_FILE = Path(__file__).with_name("app_pages.json")


def load_pages() -> dict[str, dict]:
    return {p["path"]: p for p in json.loads(PAGES_FILE.read_text())["pages"]}


def parse_try_it(value: str) -> tuple[str, str]:
    """`("command", text)` for `command: ...`, else `("page", path)` (a `page:` prefix and a
    leading slash are allowed)."""
    v = value.strip()
    if v.startswith("command:"):
        return "command", v[len("command:"):].strip()
    if v.startswith("page:"):
        v = v[len("page:"):].strip()
    return "page", v.lstrip("/")


def check_try_it(value: str, pages: dict[str, dict] | None = None) -> str | None:
    """None when the place is fine, else the reason it is not."""
    kind, target = parse_try_it(value)
    if not target:
        return "the place to try it is empty"
    if kind == "command":
        return None
    if target not in (pages if pages is not None else load_pages()):
        return f"{target!r} is not a page in the app"
    return None
