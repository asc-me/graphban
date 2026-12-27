"""decompose places the keys page that already exists, and says when a command is thin (GRPH-2725).

Seen while decomposing GRPH-P137. "The keys page shows keys with no owner…" became a
create of `web/src/features/keys/KeysView.tsx`. The page is
`web/src/features/settings/ApiKeysPanel.tsx`, named in another section of the same PRD,
and the code graph's name for that screen is the same noun. Nothing compared a
create:true screen with the page the PRD or the graph already had.

"Idle expiry and renewal" placed only `cli/src/gban/cli.py`, from `gban login`, while
the section also names `gbfleet` and a box setting. A one-touchpoint proposal was filed
with no thin mark.

Two rules, each with its own sabotage:
- A view whose panel another section frames as code that is already there ("Code
  today:"), or whose path the graph has a node for, or whose noun the graph's name
  or summary is, is that file, not a new `{Feature}View.tsx`. A backticked path the
  sentence is adding, or a bare backtick the graph has no node for, is not that
  file. Sabotage: drop the `_prd_named_view` call in `_view_homes` and the
  cross-section test proposes `KeysView.tsx`. Make `_prd_named_view` accept every
  word-matching web path and the add-new test places `KeysView.tsx` with create
  false. Drop the `_graph_view_for_noun` call and the name and summary tests
  propose `KeysView.tsx`.
- A proposal whose every touchpoint is one command, while the section also names
  another package or the box, is reported in `thin`. Sabotage: skip the `_thin_reason`
  call in `decompose` (leave `thin_why` empty) and the idle section is absent from
  `thin`.
"""
from app.services import prds as prd_svc
from tests.decompose_call import decompose

_KEYS_PANEL = "web/src/features/settings/ApiKeysPanel.tsx"
_KEYS_VIEW = "web/src/features/keys/KeysView.tsx"
_CREDENTIALS = "web/src/features/settings/CredentialsPanel.tsx"
_SESSIONS = "web/src/features/settings/SessionPanel.tsx"
_VAULT = "web/src/features/settings/VaultPanel.tsx"
_GBAN_CLI = "cli/src/gban/cli.py"

# P137's "Keys minted before owners", the sentence that fabricated KeysView.tsx.
_P137_KEYS = (
    'The keys page shows keys with no owner under "No owner (minted before sessions)", '
    "with last used and origin, and Revoke."
)
# P137's "Idle expiry and renewal": one command, and `gbfleet` and the box beside it.
_P137_IDLE = (
    "An agent key owned by a session is revoked when unused for its idle window. "
    "Default 24 hours; a box setting accepts 12 or 24. `gban` and `gbfleet` renew a "
    "key from the machine's session once idle-revoked. The box records each renewal. "
    "The command that fixes it (`gban login` on that machine) tries again."
)


def _quiet_search(monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])


def _describe(prd_id, nodes, stale=()):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd_id).project_id
        code_graph.describe_code(db, project_id=pid, nodes=nodes)
        if stale:
            code_graph.describe_code(db, project_id=pid, nodes=[], stale=list(stale))
    finally:
        db.close()


def _make(client, auth, body):
    return client.post("/api/prds", json={"title": "P137 keys", "body": body},
                       headers=auth).json()


def _section(client, auth, prd, section):
    dry = decompose(client, auth, prd["id"])
    return dry, {p["section"]: p for p in dry["proposals"]}[section]


def _screens():
    return [
        {"path": "web/src/features/rules/RulesPage.tsx", "kind": "file",
         "summary": "The Rules page."},
        {"path": "web/src/features/tracker/Tracker.tsx", "kind": "file",
         "summary": "The tracker board."},
    ]


def _keys_body(extra=""):
    return (
        "# Keys\n\n"
        "## The keys page by owner\n"
        f"Code today: `{_KEYS_PANEL}`, `MachinesPanel.tsx`.\n\n"
        "## Keys minted before owners\n"
        f"{_P137_KEYS}\n"
        f"{extra}\n\n"
        "## Acceptance\n"
        "- The keys page shows keys with no owner\n"
    )


def _view(proposal, path):
    return {e["path"]: e for e in proposal["touchpoint_evidence"]}[path]


def test_a_page_named_in_another_section_is_that_file_not_a_new_screen(
        client, auth, monkeypatch):
    """Acceptance: the panel another section names, not a create of KeysView.tsx.

    The graph has no node for ApiKeysPanel. The path-word match is silent, which is
    the decompose that filed the new screen. The PRD already wrote the path.

    Sabotage: drop the `_prd_named_view` call in `_view_homes`; this proposes
    `web/src/features/keys/KeysView.tsx` with create true and the assertions fail.
    """
    _quiet_search(monkeypatch)
    prd = _make(client, auth, _keys_body())
    _describe(prd["id"], _screens())
    _dry, view = _section(client, auth, prd, "Keys minted before owners")
    assert _KEYS_PANEL in view["touchpoints"], view["touchpoint_evidence"]
    assert _KEYS_VIEW not in view["touchpoints"], view["touchpoint_evidence"]
    placed = _view(view, _KEYS_PANEL)
    assert placed["create"] is False, placed
    assert "another section of this PRD names" in placed["evidence"], placed


def test_a_screen_the_prd_is_adding_is_a_create(client, auth, monkeypatch):
    """A path another section says to add is not an existing file (GRPH-2700).

    "Add a new screen `web/src/features/keys/KeysView.tsx`" beside "The keys page
    shows …" used to place KeysView.tsx with create false, because any backticked
    web path counted. The graph has no node for it. On the base this was a create.

    Sabotage: in `_prd_named_view`, keep every word-matching web path and skip
    `_prd_names_existing_view`. This then sees create false and fails.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Keys\n\n"
        "## A new keys screen\n"
        f"Add a new screen `{_KEYS_VIEW}` for keys.\n\n"
        "## Keys minted before owners\n"
        f"{_P137_KEYS}\n\n"
        "## Acceptance\n"
        "- The keys page shows keys with no owner\n"
    )
    prd = _make(client, auth, body)
    _describe(prd["id"], _screens())
    _dry, view = _section(client, auth, prd, "Keys minted before owners")
    assert _KEYS_VIEW in view["touchpoints"], view["touchpoint_evidence"]
    placed = _view(view, _KEYS_VIEW)
    assert placed["create"] is True, placed
    assert "another section of this PRD names" not in placed["evidence"], placed


def test_a_bare_backtick_with_no_graph_node_is_not_an_existing_view(
        client, auth, monkeypatch):
    """Naming a path, without framing it as existing code and with no graph node,
    does not make it the page. That is the same missing file filed as not-a-create.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Keys\n\n"
        "## Where the keys screen lives\n"
        f"The screen file is `{_KEYS_VIEW}`.\n\n"
        "## Keys minted before owners\n"
        f"{_P137_KEYS}\n\n"
        "## Acceptance\n"
        "- The keys page shows keys with no owner\n"
    )
    prd = _make(client, auth, body)
    _describe(prd["id"], _screens())
    _dry, view = _section(client, auth, prd, "Keys minted before owners")
    placed = _view(view, _KEYS_VIEW)
    assert placed["create"] is True, placed
    assert "another section of this PRD names" not in placed["evidence"], placed


_PAGES_KEYS = "web/src/pages/keys/KeysPanel.tsx"


def test_a_path_the_graph_holds_is_existing_without_code_today(
        client, auth, monkeypatch):
    """A backticked path the graph has a node for is that file.

    It lives under `pages/`, so the features home's path-word match never sees it,
    and the sentence does not say "Code today". The graph node is what makes it
    existing.

    Sabotage: drop `if token in known` from `_prd_names_existing_view`. This
    proposes `KeysView.tsx` and the assertions fail.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Keys\n\n"
        "## Where the keys screen lives\n"
        f"The screen file is `{_PAGES_KEYS}`.\n\n"
        "## Keys minted before owners\n"
        f"{_P137_KEYS}\n\n"
        "## Acceptance\n"
        "- The keys page shows keys with no owner\n"
    )
    prd = _make(client, auth, body)
    _describe(prd["id"], [
        *_screens(),
        {"path": _PAGES_KEYS, "kind": "file", "name": "keys panel",
         "summary": "Lists keys."},
    ])
    _dry, view = _section(client, auth, prd, "Keys minted before owners")
    assert _PAGES_KEYS in view["touchpoints"], view["touchpoint_evidence"]
    assert _KEYS_VIEW not in view["touchpoints"], view["touchpoint_evidence"]
    placed = _view(view, _PAGES_KEYS)
    assert placed["create"] is False, placed
    assert "another section of this PRD names" in placed["evidence"], placed


def test_a_live_panel_file_is_still_the_path_word_match(client, auth, monkeypatch):
    """The graph holds ApiKeysPanel and the PRD does not name it. GRPH-2700 places it
    by path words, before the PRD and noun lookups, so this stays an edit of that file.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Keys\n\n## Keys minted before owners\n"
        f"{_P137_KEYS}\n\n## Acceptance\n- The keys page shows keys with no owner\n"
    )
    prd = _make(client, auth, body)
    _describe(prd["id"], [
        *_screens(),
        {"path": _KEYS_PANEL, "kind": "file", "name": "API keys panel",
         "summary": "The Keys tab lists keys."},
    ])
    _dry, view = _section(client, auth, prd, "Keys minted before owners")
    assert _KEYS_PANEL in view["touchpoints"], view["touchpoint_evidence"]
    assert _KEYS_VIEW not in view["touchpoints"], view["touchpoint_evidence"]
    placed = _view(view, _KEYS_PANEL)
    assert placed["create"] is False, placed
    assert "existing view the section describes" in placed["evidence"], placed


def test_a_screen_the_graph_names_for_the_noun_is_that_file(client, auth, monkeypatch):
    """Acceptance: a node called "API keys panel" is the keys page when its path does
    not spell keys. A summary that only says "keys", with no page beside it, is not.

    Sabotage: drop the `_graph_view_for_noun` call in `_view_homes`; this proposes
    `KeysView.tsx` and the assertions fail.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Keys\n\n## Keys minted before owners\n"
        f"{_P137_KEYS}\n\n## Acceptance\n- The keys page shows keys with no owner\n"
    )
    prd = _make(client, auth, body)
    _describe(prd["id"], [
        *_screens(),
        {"path": _CREDENTIALS, "kind": "file", "name": "API keys panel",
         "summary": "Credential storage."},
        {"path": _VAULT, "kind": "file", "name": "Vault",
         "summary": "stores keys for later"},
    ])
    _dry, view = _section(client, auth, prd, "Keys minted before owners")
    assert _CREDENTIALS in view["touchpoints"], view["touchpoint_evidence"]
    assert _VAULT not in view["touchpoints"], view["touchpoint_evidence"]
    assert _KEYS_VIEW not in view["touchpoints"], view["touchpoint_evidence"]
    placed = _view(view, _CREDENTIALS)
    assert placed["create"] is False, placed
    assert "code graph names" in placed["evidence"], placed


def test_a_summary_that_calls_the_file_the_keys_page_is_that_file(
        client, auth, monkeypatch):
    """The graph's summary says "the keys page" and the path does not spell keys.

    Sabotage: drop the `_graph_view_for_noun` call in `_view_homes`; this proposes
    `KeysView.tsx`.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Keys\n\n## Keys minted before owners\n"
        f"{_P137_KEYS}\n\n## Acceptance\n- The keys page shows keys with no owner\n"
    )
    prd = _make(client, auth, body)
    _describe(prd["id"], [
        *_screens(),
        {"path": _SESSIONS, "kind": "file", "name": "sessions",
         "summary": "The keys page lists minted keys and who last used them."},
    ])
    _dry, view = _section(client, auth, prd, "Keys minted before owners")
    assert _SESSIONS in view["touchpoints"], view["touchpoint_evidence"]
    assert _KEYS_VIEW not in view["touchpoints"], view["touchpoint_evidence"]
    assert _view(view, _SESSIONS)["create"] is False


def test_a_command_only_proposal_that_names_another_package_is_thin(
        client, auth, monkeypatch):
    """Acceptance: idle expiry stays on cli.py and is reported thin, not filed silently.

    Sabotage: skip the `_thin_reason` call in `decompose` and leave `thin_why` empty.
    `thin` stays [] and this fails.
    """
    _quiet_search(monkeypatch)
    body = (
        "# Idle\n\n## Idle expiry and renewal\n"
        f"{_P137_IDLE}\n\n## Acceptance\n"
        "- an idle key is revoked and login renews it\n"
    )
    prd = _make(client, auth, body)
    _describe(prd["id"], [
        {"path": _GBAN_CLI, "kind": "file", "name": "gban cli",
         "summary": "registers gban login via cmd_login"},
        *_screens(),
    ])
    dry, view = _section(client, auth, prd, "Idle expiry and renewal")
    assert view["touchpoints"] == [_GBAN_CLI], view["touchpoint_evidence"]
    assert view["thin"], view
    assert "gban login" in view["thin"], view["thin"]
    assert "`gbfleet`" in view["thin"], view["thin"]
    assert "names the box" in view["thin"], view["thin"]
    assert dry["thin"] == [{"section": "Idle expiry and renewal", "why": view["thin"]}]


def test_a_command_that_is_the_whole_section_is_not_thin(client, auth, monkeypatch):
    """The control: one command, and the section names no other package and no box."""
    _quiet_search(monkeypatch)
    body = (
        "# Login\n\n## Login output\n"
        "Add a `gban login --json` flag that prints the account.\n\n"
        "## Acceptance\n- login can print the account\n"
    )
    prd = _make(client, auth, body)
    _describe(prd["id"], [
        {"path": _GBAN_CLI, "kind": "file", "name": "gban cli",
         "summary": "registers gban login via cmd_login"},
    ])
    dry, view = _section(client, auth, prd, "Login output")
    assert _GBAN_CLI in view["touchpoints"], view["touchpoint_evidence"]
    assert view["thin"] == "", view
    assert dry["thin"] == [], dry["thin"]
