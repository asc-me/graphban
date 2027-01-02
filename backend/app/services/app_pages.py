"""The app's pages a release story may send a reader to (GRPH-3769).

The web page keeps an equal copy in `web/src/features/settings/appPages.json` (each image is
built from its own folder); `tests/test_app_pages.py` holds the two equal. Each page is a path
under the project (or `settings/...`), with the roles that may use it when not everyone can, and
`hosted_only` / `self_host_only` for a page that exists on one kind of server.
"""
# area: accounts
from __future__ import annotations

PAGES: tuple[dict, ...] = (
    {'path': 'tracker'},
    {'path': 'requests'},
    {'path': 'triage'},
    {'path': 'links'},
    {'path': 'oversight'},
    {'path': 'code'},
    {'path': 'stack'},
    {'path': 'rules', 'roles': ['owner', 'admin']},
    {'path': 'roadmap'},
    {'path': 'mcp-tools'},
    {'path': 'fleet'},
    {'path': 'outposts'},
    {'path': 'harness'},
    {'path': 'impact'},
    {'path': 'flow'},
    {'path': 'activity'},
    {'path': 'contributions'},
    {'path': 'live'},
    {'path': 'runs'},
    {'path': 'memory'},
    {'path': 'lessons'},
    {'path': 'prds'},
    {'path': 'feedback-kit'},
    {'path': 'settings/deployment/updates', 'roles': ['owner', 'admin']},
    {'path': 'settings/project/mcp'},
)


def load_pages() -> dict[str, dict]:
    return {p["path"]: p for p in PAGES}


def parse_try_it(value: str) -> tuple[str, str]:
    """`("command", text)` for `command: ...`, else `("page", path)` (a `page:` prefix and a
    leading slash are allowed)."""
    v = value.strip()
    if v.startswith("command:"):
        return "command", v[len("command:"):].strip()
    if v.startswith("page:"):
        v = v[len("page:"):].strip()
    return "page", v.lstrip("/")


def check_try_it(value: str) -> str | None:
    """None when the place is fine, else the reason it is not."""
    kind, target = parse_try_it(value)
    if not target:
        return "the place to try it is empty"
    if kind == "command":
        return None
    if target not in load_pages():
        return f"{target!r} is not a page in the app"
    return None
