"""decompose of GRPH-P138 places the page, the stored state, and a kept link.

GRPH-2740. A dry run of this body gave "Signed-in state for every harness" only
``web/src/features/`` (the page shows the last result) and gave "The web page" the
CLI commands it tells a person to run, with no ``web/src/`` path and no ``ui_items``
row. No section depended on "One harness roster". The one cycle that was cut did
not say which link stayed.

The body below is GRPH-P138 (body_hash b325459cf47fcb34), embedded so the test
does not read the ledger.

Sabotage: make ``_ui_work`` return False. "The web page" keeps a ``cli/`` path,
gains no ``web/src/`` path, and leaves ``ui_items``. This test fails.
"""
from app.services import prds as prd_svc
from tests.prd_approve import approve_id

# GRPH-P138, approved v1.0. Embedded; a live fetch would test a different document.
_P138 = "## Problem\n\nA person can't see, in one place, which agent CLIs each machine has, which of them work, and which one a drain will actually start. Read from main on 2026-12-22:\n\n- `gban`'s machine report (`cli/src/gban/machine.py`) detects five harnesses: claude, grok, codex, gbagent and qwen (`HARNESSES`). Fleet has more adapters than that: agy, cursor-agent and dsh are also adapters in `fleet/src/gbfleet/adapters/`, but no report mentions them.\n- Only harnesses on PATH are reported. A supported harness that isn't installed is simply missing from the report, so \"not installed\" and \"not supported\" look the same.\n- The web shows harnesses in one place only: the Local harnesses panel in AI settings (`LocalHarnessesPanel.tsx`). It lists what `GET /api/machines/harnesses` offers as a provider for the box's own AI, which is claude and grok. Codex, gbagent and qwen are reported and stored but never shown.\n- Signed-in state is known only for claude and grok, through the bridge probe. Every other harness reports `not_probed`, so a harness that is installed but signed out (the 2026-12-02 qwen 403, the 2026-12-16 grok 401) is found only when a drain child dies.\n- The tier map (`/api/fleet/tier-map`) says which adapter and model serve cheap, frontier and s. No screen puts it next to what each machine has installed, so a tier pointing at a harness a machine lacks is found the same way: a dead child.\n- Nothing in the terminal lists harnesses either. `gban harness` has serve, install, uninstall and status for the bridge only.\n\nOpen Design's \"Local CLI\" settings page is the reference the owner liked: one row per installed CLI (icon, name, vendor line, version, model), a Test button that shows a real reply and its time, Rescan, and a collapsed list of supported CLIs that aren't installed.\n\n## Goals\n\n- For each machine, a person sees every harness fleet supports: installed or not, version, signed-in state, and which tier it serves on this project.\n- A person can test one harness on one machine and see a real reply, its time, or the reason it failed.\n- The same list is readable in the terminal on the machine itself.\n- A tier pointing at a harness a machine doesn't have, or has signed out, is visible before a drain starts a child on it.\n\n## Non-goals\n\n- Installing or signing in to a harness for the user. The page shows the install or sign-in command; a person runs it.\n- Changing the tier map from this page. It links to where the tier map is edited.\n- Offering more harnesses as a provider for the box's own AI. Which harnesses are offered stays as P106 decided.\n- API-key providers (the \"API providers\" tab in Open Design). That is BYOK settings, which already exist.\n- Benchmarking. Test is one short round trip, not a bench run (P108 owns the bench).\n\n## One harness roster\n\n`gban` and fleet read the same list of supported harnesses: adapter name, binary, display name, vendor line, and the install and sign-in commands. It covers every fleet adapter (agy, claude, codex, cursor-agent, dsh, gbagent, grok, qwen-code). A new fleet adapter appears on the page once it is added to the roster, with no web change.\n\nOwner accepted: gbfleet owns the roster: each adapter carries its display name, vendor line, and install and sign-in commands. `gban` reads it from `gbfleet harnesses --json`, and falls back to a copy it ships with only when gbfleet isn't installed. A new adapter then needs a fleet release but no web change, because the box renders whatever the report carries.\n\nOwner accepted: when gban's shipped copy and gbfleet's roster disagree, gbfleet wins, because it is what starts the children. gban's copy is used only when gbfleet is missing, and the machine report says which roster it used (gbfleet with its version, or gban's shipped copy).\n\nOwner accepted: on a machine without gbfleet, a harness missing from gban's shipped copy isn't shown; there is no guessing from binaries on PATH. The machine's card says \"list from gban 0.8.x \u2014 install gbfleet for the full list\", and the next report after gbfleet is installed uses gbfleet's roster.\n\nThe machine report carries every roster entry, not only those on PATH: `installed` true or false, version when installed, and state. A harness that isn't installed reports state `not_installed`.\n\n## Signed-in state for every harness\n\nA harness that is installed reports one of `available`, `not_signed_in`, `error` or `not_tested`, taken from the last Test on that machine (see Test), with the time of that test. A state is never guessed from the binary being present: until a Test has run, an installed harness reads `not_tested`, never `available`.\n\nThe bridge probe for claude and grok keeps working as it does today and counts as a Test.\n\nOwner accepted: after 24 hours a result shows greyed out with its age (\"tested 3 days ago\"), and the tier warning treats that harness as \"not tested recently\" rather than trusting the old state. The warning sits on the row; there is no page banner.\n\nOwner accepted: the latest test always wins, because the state means what the last test said. The row shows the error and keeps the previous good result next to it (\"last available 2 h ago\"), so a one-off failure is easy to tell from a broken harness. There is no automatic retry.\n\nDecided by the owner's earlier answers (the page shows the last result the box has and when that test ran; after 24 hours a result shows greyed out): a local test result the box never received does not exist for the page: the page knows only results the box holds, ages each by when its test ran, and greys it after 24 hours like any other, so a result that never synced shows the older result going grey, never a fresh one.\n\n## Test\n\n`gban harness test <name>` on a machine runs one short prompt through that harness the way a fleet child starts it (same adapter, same isolated home), and prints the state, the reply's first line, and the time taken, or the error.\n\nOwner accepted: each test runs in its own fresh temporary home, set up the way a fleet child's is, so it never shares state with the bridge or a running child. If the test itself can't start (no home, spawn refused), it reports `error` with the reason \"test could not start: \u2026\", which keeps it apart from a harness that started and failed.\n\nOwner accepted: `gban harness test` sends its result to the box as soon as the test finishes. If the box can't be reached, it prints an UNKNOWN line naming the server and the reason, keeps the result, and sends it with the next machine report. The web page refetches when it regains focus and after Test or Rescan, with no live push.\n\nOwner accepted: the box stores the time each test ran and the time it was received, and the page always shows when the test ran (\"tested 5 min ago\"). A result that was held back appears on the next refetch (on focus, Test or Rescan) once the machine has reported. If the page itself fails to load, it shows a load-error banner and never presents old data as current. The page doesn't try to show \"not yet sent\": it shows the last result the box has, and when that test ran.\n\nThe web Test button runs the same test on that machine through the harness bridge when the bridge is running there. When it isn't, the button is replaced by the `gban harness test <name>` command to run on that machine, and the row shows the last result and when it ran.\n\nA test has a time limit (the bridge already gives up at 30 seconds). Running out of time is an `error` with the reason \"no reply in 30 s\", never `available`.\n\nOwner accepted: while a web Test waits, the row shows \"Testing\u2026\" with the seconds elapsed and that row's Test button is disabled; the other rows stay usable. A refused bridge connection shows the error at once. Otherwise the box gives up at 35 seconds (the 30-second test plus a margin) and records `error` with the reason \"no reply from the machine\".\n\nOwner accepted: tests on different harnesses of the same machine run side by side, since each runs in its own temporary home; nothing is queued or killed. A second Test on the same harness while one is running joins the running test instead of starting another.\n\n## Terminal list\n\n`gban harness list` prints one line per roster harness on this machine: name, installed version or \"not installed\", state with the time of its last test, and the tier it serves on the current project. `--rescan` re-detects and sends a fresh report. Not-installed harnesses come last with their install command.\n\n## The web page\n\nA Harnesses section in Settings \u2192 Machines, one card per machine that has reported:\n\n- Installed harnesses (N): icon, name, vendor line, version, state, the tier it serves on this project (for example \"frontier \u00b7 claude:opus\"), and Test.\n- Not installed (N), collapsed: each with its install command.\n- Rescan, which asks for a fresh report. A machine that can't be reached says so and shows `gban harness list --rescan` to run there.\n- A warning on the machine's card when a tier in the tier map names a harness this machine doesn't have installed, or has signed out.\n\nThe page reads the machine reports and the tier map. A machine that has never reported isn't listed; an empty page says what to run (`gban setup` or `gban doctor`).\n\nOwner accepted: the tier column follows the project that's open; the tier map is per project, and switching project refetches that project's tier map, like the rest of the project-scoped settings.\n\n## Acceptance\n\n### One harness roster\n- `gban` and gbfleet read the same roster, and a test fails if any fleet adapter is missing from it.\n- A machine report lists every roster harness; one not on PATH reports `installed: false` and state `not_installed`. A test pins it with a fixture PATH holding two of the eight binaries.\n\n### Signed-in state for every harness\n- An installed harness with no test on record reports `not_tested`, never `available`. A test pins it. Sabotage: report `available` when the binary is found; the test fails.\n- The state and time of the last test are stored and returned by the machines API. A backend test pins it on SQLite and Postgres.\n\n### Test\n- `gban harness test <name>` against a fake adapter that replies prints the state `available`, the reply and the time; against one that never replies, after the time limit, it prints `error` and \"no reply\". A test pins both.\n- `gban harness test` for a harness that isn't installed exits non-zero, names the install command, and runs nothing. A test pins it.\n- The web Test button calls the bridge when the machine's bridge is reachable and shows the reply and time; when it isn't, the row shows the CLI command and the last result. A frontend test pins both.\n\n### Terminal list\n- `gban harness list` prints installed harnesses first, then not-installed ones with their install command, and the tier each serves on the current project from the tier map. A test pins it with a fake server.\n\n### The web page\n- The page shows, per machine, installed and not-installed harnesses with version, state and served tier. A frontend test pins it.\n- A tier that names a harness the machine doesn't have installed, or has signed out, shows a warning on that machine's card naming the tier. A frontend test pins it.\n- An empty page names `gban setup` and `gban doctor`. A frontend test pins it.\n"

_NODES = [
    {"path": "web/src/features/rules/RulesPage.tsx", "kind": "file",
     "summary": "The Rules page."},
    {"path": "web/src/features/tracker/Tracker.tsx", "kind": "file",
     "summary": "The tracker board."},
    {"path": "web/src/features/ai/LocalHarnessesPanel.tsx", "kind": "file",
     "name": "Local harnesses",
     "summary": "The Local harnesses panel in AI settings."},
    {"path": "cli/src/gban/machine.py", "kind": "file",
     "summary": "Machine report. Detects harnesses."},
    {"path": "cli/src/gban/doctor.py", "kind": "file", "summary": "gban doctor"},
    {"path": "cli/src/gban/harness.py", "kind": "file",
     "summary": "gban harness serve, test, list"},
    {"path": "cli/src/gban/setup.py", "kind": "file", "summary": "gban setup"},
    {"path": "cli/src/gban/cli.py", "kind": "file", "summary": "gban commands"},
    {"path": "backend/app/routers/machines.py", "kind": "file",
     "summary": "Machine report routes."},
    {"path": "backend/app/services/machines.py", "kind": "file",
     "summary": "Machine reports stored and returned."},
    {"path": "backend/app/models/__init__.py", "kind": "file",
     "summary": "Models including the machine."},
    {"path": "backend/alembic/versions/0001_init.py", "kind": "file",
     "summary": "migrations"},
    {"path": "backend/tests/test_machines.py", "kind": "file",
     "summary": "machines API tests"},
]

_ROSTER = "One harness roster"
_SIGNED = "Signed-in state for every harness"
_PAGE = "The web page"
_DEPENDS = (_SIGNED, "Test", "Terminal list", _PAGE)


def _quiet_search(monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])


def _describe(prd_id, nodes):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd_id).project_id
        code_graph.describe_code(db, project_id=pid, nodes=nodes)
    finally:
        db.close()


def _dry(client, auth):
    prd = client.post("/api/prds", json={"title": "Harnesses", "body": _P138},
                      headers=auth).json()
    _describe(prd["id"], _NODES)
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    return dry, {p["section"]: p for p in dry["proposals"]}


def _paths(proposal):
    """Every path the proposal would hand a builder, including a split's pieces."""
    paths = list(proposal["touchpoints"])
    for sub in proposal.get("sub_items") or []:
        paths.extend(sub.get("touchpoints") or [])
    return paths


def test_p138_places_the_page_the_stored_state_and_the_roster(client, auth, monkeypatch):
    """The four acceptance readings of one dry run of GRPH-P138.

    Sabotage: ``_ui_work`` returns False. The page assertions fail: a ``cli/`` path
    remains, no ``web/src/`` path is proposed, and ``ui_items`` does not name the page.
    """
    _quiet_search(monkeypatch)
    dry, by = _dry(client, auth)

    page = _paths(by[_PAGE])
    assert any(t.split("::", 1)[0].startswith("web/src/") for t in page), page
    assert not any(t.split("::", 1)[0].startswith("cli/") for t in page), page
    assert any(u["section"] == _PAGE for u in dry["ui_items"]), dry["ui_items"]

    signed = _paths(by[_SIGNED])
    assert any(t.split("::", 1)[0].startswith("backend/") for t in signed), signed
    assert any(t.split("::", 1)[0].startswith("cli/src/gban/") for t in signed), signed
    assert not any(t.split("::", 1)[0].startswith("web/") for t in signed), signed
    assert "cli/src/gban/machine.py" in signed, signed
    assert "backend/app/services/machines.py" in signed, signed

    for section in _DEPENDS:
        deps = [d["section"] for d in by[section]["depends_on"]]
        assert _ROSTER in deps, (section, deps)

    # GRPH-2767. The cycles GRPH-2740 saw were the heading "Test" matching every
    # "test": the web page waited on Test, Test named the web page, and the cut
    # kept the false edge. Those cycles are gone with that match. The two unit
    # tests below still pin how a real cycle names the edge that stayed.
    assert dry["link_cycles"] == [], dry["link_cycles"]


def _edge(section, depends_on):
    return {"section": section, "depends_on": depends_on,
            "why": f"{section} names {depends_on}", "matched": depends_on}


def test_a_cycle_cut_names_the_reverse_link_that_stayed():
    """The edge that remains is named. Alpha naming Beta is cut; Beta naming Alpha stays."""
    kept, cycles = prd_svc.break_link_cycles(
        [_edge("Alpha", "Beta"), _edge("Beta", "Alpha")], ["Alpha", "Beta"])
    assert len(cycles) == 1
    cut = cycles[0]["cut"]
    assert (cut["section"], cut["depends_on"]) == ("Alpha", "Beta")
    assert (cycles[0]["kept"]["section"], cycles[0]["kept"]["depends_on"]) == ("Beta", "Alpha")
    assert 'kept "Beta" depends on "Alpha" instead' in cycles[0]["reason"]
    assert [(e["section"], e["depends_on"]) for e in kept] == [("Beta", "Alpha")]


_MACHINES_PANEL = "web/src/features/settings/MachinesPanel.tsx"


def test_p138_web_page_is_the_settings_panel_the_body_names(client, auth, monkeypatch):
    """"The web page" is MachinesPanel, the screen the body names (GRPH-2755).

    The heading's words would fabricate ``web/src/features/web/WebView.tsx``.
    The body says the page is a Harnesses section in Settings → Machines, and
    that panel already exists.

    Sabotage: drop the ``_settings_screen`` call in ``_view_homes`` so the
    heading names the view again. This proposes ``WebView.tsx`` and fails.
    """
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": "Harnesses", "body": _P138},
                      headers=auth).json()
    _describe(prd["id"], [
        *_NODES,
        {"path": _MACHINES_PANEL, "kind": "file", "name": "Machines",
         "summary": "Settings → Machines: one card per machine."},
    ])
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = {p["section"]: p for p in dry["proposals"]}
    page = _paths(by[_PAGE])
    assert any(t.split("::", 1)[0].startswith("web/src/features/settings/")
               for t in page), page
    assert _MACHINES_PANEL in page, by[_PAGE]["touchpoint_evidence"]
    assert not any(t.split("::", 1)[0].startswith("web/src/features/web/")
                   for t in page), page


def test_a_cycle_cut_with_no_reverse_says_none_was_kept():
    """A cut that has no opposite edge says none was kept in its place."""
    kept, cycles = prd_svc.break_link_cycles(
        [_edge("A", "B"), _edge("B", "C"), _edge("C", "A")], ["A", "B", "C"])
    assert len(cycles) == 1
    cut = cycles[0]["cut"]
    assert (cut["section"], cut["depends_on"]) == ("B", "C")
    assert cycles[0]["kept"] is None
    assert "none was" in cycles[0]["reason"]
    assert {(e["section"], e["depends_on"]) for e in kept} == {("A", "B"), ("C", "A")}


class _SearchHit:
    def __init__(self, path):
        self.path = path


# Three trees search can attach between the dry run and the create. None is in
# the described graph and the roster does not name them, so only a live search
# hit proposes them. "One harness roster" measures no areas on the quiet dry
# run, so it is offered whole. Three areas is over the touchpoint threshold, so
# the same body splits into part 1 and part 5 when only the create sees the hits.
# Test is already split on its three clauses; the hits still change its paths.
_SEARCH_NOISE = (
    "fleet/src/gbfleet/adapters/agy.py",
    "web/src/features/settings/MachinesPanel.tsx",
    "backend/app/routers/extra_noise.py",
)


def _shape(proposal):
    """The items a proposal would file: titles, split pieces, and touchpoints."""
    return {
        "section": proposal["section"],
        "title": proposal.get("title"),
        "touchpoints": list(proposal["touchpoints"]),
        "subs": [{
            "heading": s["heading"],
            "title": s["title"],
            "touchpoints": list(s["touchpoints"]),
        } for s in proposal.get("sub_items") or []],
    }


def _all_touchpoints(proposal):
    paths = list(proposal["touchpoints"])
    for sub in proposal.get("sub_items") or []:
        paths.extend(sub.get("touchpoints") or [])
    return paths


def test_p138_dry_run_and_create_propose_the_same_items(client, auth, monkeypatch):
    """Dry run and create on GRPH-P138 file the same pieces (GRPH-2767).

    ``measure_size`` reads the touchpoints ``propose_touchpoints`` got from
    ``search_code``. That search is not an argument of either call. On this body
    "One harness roster" is under the clause and body limits and places no area,
    so the dry run offers it whole. Three search hits the create sees, in three
    trees, put it over the area limit and split it into part 1 and part 5.
    ``_quiet_search`` hides that by making both calls see no hits. Test is
    already split on its clauses; the same hits also change its paths.

    The create's search returns those hits, and the in-process copy of the dry
    run is dropped so create has to read the resolution the dry run stored on
    its job. The shapes still match, the roster stays whole, and none of the
    noise paths is filed.

    Sabotage: ``_prior_resolution`` returns None, so create resolves search
    again. The roster the create files is part 1 and part 5, and this test fails.
    """
    phase = {"hits": []}

    def search(*_args, **_kwargs):
        return list(phase["hits"])

    monkeypatch.setattr("app.services.code_graph.search_code", search)
    prd = client.post("/api/prds", json={"title": "Harnesses", "body": _P138},
                      headers=auth).json()
    _describe(prd["id"], _NODES)
    # Approved before either decompose, so both calls read one body. Approving
    # between them can append a drain-cost line and the stored resolution
    # correctly refuses a different text.
    approve_id(prd["id"])
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    assert "touchpoint_resolution" not in dry
    roster = next(p for p in dry["proposals"] if p["section"] == "One harness roster")
    assert roster.get("sub_items") in ([], None), roster.get("sub_items")
    dry_paths = [t for p in dry["proposals"] for t in _all_touchpoints(p)]
    assert not any(path in dry_paths for path in _SEARCH_NOISE), dry_paths
    phase["hits"] = [(_SearchHit(path), 0.95) for path in _SEARCH_NOISE]
    # Another worker does not have this process's dict. The stored dry run is
    # what it reads. Leaving the dict in place would pass even if create never
    # opened the job. Absent on a tree that does not record a resolution, which
    # is the divergence this test exists to fail.
    cache = getattr(prd_svc, "_RESOLUTION_BY_PRD", None)
    if cache is not None:
        cache.clear()
    made = client.post(f"/api/prds/{prd['id']}/decompose?create=true",
                       headers=auth).json()
    assert "touchpoint_resolution" not in made
    dry_shapes = [_shape(p) for p in dry["proposals"]]
    made_shapes = [_shape(p) for p in made["proposals"]]
    assert dry_shapes == made_shapes, (dry_shapes, made_shapes)
    made_roster = next(p for p in made["proposals"] if p["section"] == "One harness roster")
    assert made_roster.get("sub_items") in ([], None), made_roster.get("sub_items")
    made_paths = [t for p in made["proposals"] for t in _all_touchpoints(p)]
    assert not any(path in made_paths for path in _SEARCH_NOISE), made_paths
    test = next(p for p in dry["proposals"] if p["section"] == "Test")
    filed = []
    from app.db import SessionLocal
    from app.models import Item
    db = SessionLocal()
    try:
        for iid in made["created"]:
            row = db.get(Item, iid)
            if row is not None and row.prd_section == "Test":
                filed.append(row.title)
    finally:
        db.close()
    assert sorted(filed) == sorted(s["title"] for s in (test.get("sub_items") or []))


_CALLER_PATH = "backend/app/services/roster_override.py"


def test_p138_caller_touchpoints_are_not_replaced_by_the_dry_run(client, auth, monkeypatch):
    """A create that names paths files those paths, not the dry run's list.

    The dry run's resolution is what a create with no touchpoint argument
    reuses. A caller list is a correction. Replaying the dry run over it would
    drop the path this call named.

    Sabotage: reuse the resolution even when ``touchpoints`` is set. The roster
    item does not carry ``roster_override.py`` and this test fails.
    """
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": "Harnesses", "body": _P138},
                      headers=auth).json()
    _describe(prd["id"], _NODES)
    approve_id(prd["id"])
    client.post(f"/api/prds/{prd['id']}/decompose", headers=auth)
    from app.db import SessionLocal
    db = SessionLocal()
    try:
        made = prd_svc.decompose(
            db, prd_svc.get_prd(db, prd["id"]), create=True,
            touchpoints={_ROSTER: [_CALLER_PATH]})
    finally:
        db.close()
    roster = next(p for p in made["proposals"] if p["section"] == _ROSTER)
    assert _CALLER_PATH in _paths(roster), roster.get("touchpoints")


def test_p138_test_part_5_gets_web_and_backend_paths(client, auth, monkeypatch):
    """"Test" part 5 is the web button, so it is not only the CLI file (GRPH-2767).

    The piece names the web Test button and the harness bridge. Inheriting the
    section's `cli/src/gban/harness.py` left the builder without the page or
    the machines API.

    Sabotage: skip ``_piece_named_layers``. Part 5 keeps only the inherited
    CLI path and this test fails.
    """
    _quiet_search(monkeypatch)
    dry, by = _dry(client, auth)
    test = by["Test"]
    part5 = next(s for s in test["sub_items"]
                 if s["heading"].startswith("part 5:"))
    paths = [t.split("::", 1)[0] for t in part5["touchpoints"]]
    assert any(p.startswith("web/src/") for p in paths), part5
    assert any(p.startswith("backend/") for p in paths), part5
    assert part5.get("touchpoints_inherited") is not True, part5


def test_p138_signed_in_state_does_not_depend_on_the_word_test(client, auth, monkeypatch):
    """A heading that is the common word "Test" is not a link on every "test" (GRPH-2767).

    "Signed-in state for every harness" says "see Test" and "last Test". The
    result is stored by the state section, so waiting on Test reversed the
    order.

    Sabotage: let ``_heading_matcher("Test")`` match any "test" by making
    ``_common_word_heading`` return False. The signed-in section depends on
    Test again and this test fails.
    """
    _quiet_search(monkeypatch)
    _dry_out, by = _dry(client, auth)
    deps = [d["section"] for d in by[_SIGNED]["depends_on"]]
    assert "Test" not in deps, by[_SIGNED]["depends_on"]
    cited = prd_svc.propose_section_links(
        [_SIGNED, "Test"],
        {_SIGNED: 'The row reads the last result (see "Test").',
         "Test": "Run one short prompt."},
        {_SIGNED, "Test"},
    )[0]
    assert any(e["section"] == _SIGNED and e["depends_on"] == "Test" for e in cited), cited
    named = prd_svc.propose_section_links(
        [_SIGNED, "Test"],
        {_SIGNED: "The row reads the last result from the Test section.",
         "Test": "Run one short prompt."},
        {_SIGNED, "Test"},
    )[0]
    assert any(e["section"] == _SIGNED and e["depends_on"] == "Test" for e in named), named
