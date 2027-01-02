"""The shell asks for numbers, not collections (GRPH-431).

Reported as "the PRD page isn't loading" on the live instance. It was not failing — every
request returned 200. One load of `/prds` fetched 765 KB of items, 740 KB of memory shards and
621 KB of candidates to render three nav badges and one stat, while the data the page exists to
show was 2.8 KB. nginx logged three `upstream response is buffered to a temporary file`
warnings serving a single view. It presents as a hang precisely because it is not an error:
there is no message and nothing to retry, and it degrades linearly with project age.

The load-bearing test here is `test_counts_match_the_collections_they_replace`. A count that
disagrees with the list it labels — a badge reading 4 above a list of 7 — is worse than the slow
badge it replaced, and it is the failure this change could plausibly introduce, since `review`
is defined by a Python-side expiry filter rather than by SQL.
"""
import datetime as dt

import pytest

from app.services import memory as mem_svc
from app.services import projects as proj_svc

from tests.decoy import assert_populated


@pytest.fixture()
def db(client):
    """Depends on `client` so the app has started and the database is reset — the same shape
    every other suite here uses."""
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _seed(db, project_id="core", *, items=3, in_progress=1, requests=2, candidates=2):
    from app.services import items as items_svc
    from app.services import requests as req_svc

    for i in range(items):
        it = items_svc.create_item(db, title=f"item {i}", project_id=project_id)
        if i < in_progress:
            items_svc.update_item(db, it.id, status="in_progress")
    for i in range(requests):
        req_svc.create_request(db, type_="feedback", title=f"req {i}", project_id=project_id)
    for i in range(candidates):
        mem_svc.add_memory(db, text_body=f"cand {i}", project_id=project_id, status="candidate")


def test_counts_match_the_collections_they_replace(db, decoy):
    """The pin. Each number must equal `len()` of the list the shell used to fetch, including
    the expiry rule — otherwise the badge and the page it links to disagree, and the badge is
    the one people trust because it is always on screen."""
    _seed(db)

    counts = proj_svc.shell_counts(db, "core")

    from app.services import items as items_svc
    from app.services import requests as req_svc

    assert counts["items"] == len(items_svc.list_items(db, project_id="core"))
    assert counts["items_in_progress"] == len(
        items_svc.list_items(db, project_id="core", status="in_progress")
    )
    assert counts["requests"] == len(req_svc.list_requests(db, project_id="core"))

    auto = mem_svc.auto_triaged_shards(db, project_id="core")
    expected_review = len(mem_svc.list_shards(db, project_id="core", status="candidate")) + sum(
        1 for s in auto if s.scoring_source in ("trusted", "agent")
    )
    assert counts["review"] == expected_review

    # The Jump-to populations. `new` is the triage queue's own word for untriaged;
    # the Lessons header is the unfiltered catalog total. A count that used a
    # private status string would disagree with the page the tile links to.
    assert counts["triage_new"] == sum(
        1 for r in req_svc.list_requests(db, project_id="core") if r.status == "new"
    )
    assert counts["lessons_published"] == mem_svc.list_lessons(
        db, "core", readable_project_ids={"core"},
    )["total"]


def test_an_expired_candidate_leaves_the_review_count(db):
    """`review` is not a SQL `count(*)`, and this is why. `list_shards` drops expired candidates
    in Python via `age_state`, so a hand-written count over the same table would keep counting
    one the queue no longer shows. Ages a candidate past the cutoff and asserts both move
    together."""
    _seed(db, candidates=2)
    before = proj_svc.shell_counts(db, "core")["review"]

    stale = mem_svc.list_shards(db, project_id="core", status="candidate")[0]
    stale.created_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(
        days=mem_svc.CANDIDATE_EXPIRY_DAYS + 1
    )
    db.commit()

    assert mem_svc.age_state(stale) == "expired", "the fixture did not actually expire it"
    assert proj_svc.shell_counts(db, "core")["review"] == before - 1


def test_no_project_counts_nothing(db):
    """Asking bare must not count the whole instance. `useItems()` called without a project id
    is how a nav badge starts reporting every project on the box."""
    _seed(db)
    assert proj_svc.shell_counts(db, None) == {
        "items": 0, "items_in_progress": 0, "requests": 0, "review": 0,
        "triage_new": 0, "lessons_published": 0,
        "items_open": 0, "requests_untriaged": 0, "code_nodes": 0, "mcp_tools": 0,
        "fleet_agents": 0, "outposts": 0, "live_agents": 0,
        "agents_online": 0, "triage_waiting": 0, "blocked": 0, "in_progress": 0,
        "memory_to_review": 0, "shards": 0,
    }


def test_the_counts_endpoint_is_small(client, auth):
    """The budget. The point of this change is the wire, so the wire is what is asserted —
    2.1 MB of collections became a payload measured in bytes, and a regression that reintroduced
    rows would show up here rather than as a slow page nobody can pin down."""
    r = client.get("/api/projects/core/counts", headers=auth)
    assert r.status_code == 200
    assert set(r.json()) == {
        "items", "items_in_progress", "requests", "review",
        "triage_new", "lessons_published",
        # The sidebar badges (GRPH-1132).
        "items_open", "requests_untriaged", "code_nodes", "mcp_tools",
        "fleet_agents", "outposts", "live_agents",
        # The canonical measures (GRPH-2143). `triage_waiting` is `?include=` only: it costs
        # a Triage render and this read is fetched on every route.
        "agents_online", "blocked", "in_progress",
        "memory_to_review", "shards",
    }
    assert all(isinstance(v, int) for v in r.json().values())
    # 18 integers with their names. Still bytes, not the megabytes this replaced.
    assert len(r.content) < 600, f"counts payload grew to {len(r.content)} bytes"


def test_shard_limit_caps_live_shards_not_rows_read(db):
    """`limit` is applied after the expiry filter. Applying it in SQL would cap rows read and
    then drop expired ones from that page, so a caller asking for 5 could get 3 and read it as
    "that is all there is"."""
    for i in range(6):
        mem_svc.add_memory(db, text_body=f"shard {i}", project_id="core", status="candidate")
    old = mem_svc.list_shards(db, project_id="core", status="candidate")[0]
    old.created_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(
        days=mem_svc.CANDIDATE_EXPIRY_DAYS + 1
    )
    db.commit()

    live = mem_svc.list_shards(db, project_id="core", status="candidate")
    assert len(mem_svc.list_shards(db, project_id="core", status="candidate", limit=3)) == 3
    assert len(mem_svc.list_shards(db, project_id="core", status="candidate", limit=99)) == len(live)


def test_the_counts_are_pinned_to_their_project(db, decoy):
    """Removing the WHERE must fail HERE, because it fails nowhere else (GRPH-436).

    Every other test in this file seeds `core` alone, and with one project "count this
    project" and "count the instance" return the same number — so deleting
    `.where(model.project_id == project_id)` left all five of them green. Measured during the
    review of GRPH-431, not supposed.

    Note what the fix actually is: the FIXTURE, not the assertions. Once a second populated
    project exists, `test_counts_match_the_collections_they_replace` above becomes able to
    fail too — its `count == len(list)` comparison was always the right assertion and simply
    had nothing to differ from. This test states the property directly so the reason survives
    someone re-reading it later. `test_counts_match_the_collections_they_replace` above now
    takes the same fixture and fails under the same mutation.

    Seed-tolerant on purpose: `core` arrives with the prototype dataset already in it, so
    every number here is compared against the collection it labels rather than a literal. A
    literal was the first version and it failed at 12 == 3, which is the fixture talking, not
    the code under test.
    """
    assert_populated(db, decoy)
    _seed(db, items=3, in_progress=1, requests=2, candidates=2)

    from app.services import items as items_svc
    from app.services import requests as req_svc

    did = decoy["project_id"]
    core_items = items_svc.list_items(db, project_id="core")
    decoy_items = items_svc.list_items(db, project_id=did)

    # The control. If the decoy is empty, "excluded" and "never existed" are the same
    # observation and everything below passes for the wrong reason.
    assert len(decoy_items) >= decoy["items"], "the decoy has no items to leak"

    core = proj_svc.shell_counts(db, "core")
    other = proj_svc.shell_counts(db, did)

    assert core["items"] == len(core_items), "core counted rows belonging to another project"
    assert core["items_in_progress"] == len(
        items_svc.list_items(db, project_id="core", status="in_progress"))
    assert core["requests"] == len(req_svc.list_requests(db, project_id="core"))

    # The other direction: each project sees its own. A count that returned the instance
    # total would satisfy neither, but a count that returned ZERO would satisfy the first.
    assert other["items"] == len(decoy_items), "the decoy cannot see its own rows"
    assert other["requests"] == len(req_svc.list_requests(db, project_id=did))
    assert core["items"] != len(core_items) + len(decoy_items)

    core_new = [r for r in req_svc.list_requests(db, project_id="core") if r.status == "new"]
    other_new = [r for r in req_svc.list_requests(db, project_id=did) if r.status == "new"]
    assert len(other_new) >= decoy["requests"], "the decoy has no untriaged requests to leak"
    assert core["triage_new"] == len(core_new), "core counted another project's queue"
    assert other["triage_new"] == len(other_new), "the decoy cannot see its own queue"


def test_jump_counts_match_the_views_including_zero(client, auth, db):
    """Triage *N new* and Lessons *N published* are the views' populations.

    Zero is a real project with nothing in either queue, not an absent field.
    A candidate, a linked request, and a request already `triaging` stay out.
    A project-local lesson next door stays out; an org-reach lesson next door
    is in the Lessons catalog, so it is in the count. A report filed next door
    does not move this project's triage tile.
    """
    from app.models import Project
    from app.services import items as items_svc
    from app.services import requests as req_svc

    pid = proj_svc.create_project(
        db, name="Jump counts", owner_user_id="u1", tag="JUMP",
    ).id
    other = proj_svc.create_project(
        db, name="Next door", owner_user_id="u1", tag="NEXT",
    ).id

    def counts():
        return proj_svc.shell_counts(db, pid)

    def queue():
        r = client.get(f"/api/requests/triage?project_id={pid}", headers=auth)
        assert r.status_code == 200, r.text
        return r.json()

    def catalog_total():
        return mem_svc.list_lessons(db, pid, readable_project_ids={pid})["total"]

    assert counts()["triage_new"] == 0
    assert counts()["lessons_published"] == 0
    assert queue() == []
    assert catalog_total() == 0

    mem_svc.add_memory(
        db, text_body="still a candidate", project_id=pid,
        status="candidate", auto_triage=False,
    )
    assert counts()["lessons_published"] == 0

    mem_svc.add_memory(
        db, text_body="stood behind", project_id=pid,
        status="published", auto_triage=False,
    )
    assert counts()["lessons_published"] == 1
    assert catalog_total() == 1

    mem_svc.add_memory(
        db, text_body="theirs alone", project_id=other,
        status="published", auto_triage=False,
    )
    assert counts()["lessons_published"] == 1, "a project-local lesson next door leaked"

    org = mem_svc.add_memory(
        db, text_body="org lesson", project_id=other,
        status="published", auto_triage=False,
    )
    org.reach = "org"
    db.commit()
    assert counts()["lessons_published"] == 2
    assert catalog_total() == 2

    mem_svc.add_memory(
        db, text_body="global lesson", project_id=None,
        status="published", auto_triage=False,
    )
    assert counts()["lessons_published"] == 3
    assert catalog_total() == 3
    project = db.get(Project, pid)
    project.share_global_memory = False
    db.commit()
    assert counts()["lessons_published"] == 2, "opting out of global memory still counted it"
    assert catalog_total() == 2

    req_svc.create_request(db, type_="bug", title="just arrived", project_id=pid)
    assert counts()["triage_new"] == 1

    req_svc.create_request(db, type_="bug", title="next door report", project_id=other)
    assert counts()["triage_new"] == 1, "another project's report joined this queue"

    linked = req_svc.create_request(db, type_="bug", title="already linked", project_id=pid)
    item = items_svc.create_item(db, title="from the request", project_id=pid)
    req_svc.link_request(db, linked.id, item.id)

    mid = req_svc.create_request(db, type_="feedback", title="being triaged", project_id=pid)
    mid.status = "triaging"
    db.commit()

    assert counts()["triage_new"] == 1
    titles = {row["request"]["title"] for row in queue()}
    assert titles == {"just arrived"}


def test_jump_counts_are_aggregates_whatever_the_queue_length(db):
    """Adding rows must not add statements. A per-row loop, or `list_lessons`
    (which clusters every shard), would grow with the queue. Sabotage: replace
    either COUNT with a fetch-and-len and this fails."""
    from sqlalchemy import event

    from app.db import engine
    from app.services import requests as req_svc

    def measure():
        seen: list[str] = []

        def hook(conn, cursor, statement, parameters, context, executemany):
            seen.append(statement)

        event.listen(engine, "before_cursor_execute", hook)
        try:
            proj_svc.shell_counts(db, "core")
        finally:
            event.remove(engine, "before_cursor_execute", hook)
        return seen

    # Warm the session first. A Project already in the identity map is not
    # selected again, so the first call of a fresh session issues statements
    # the second call does not — which would look like the count shrinking.
    proj_svc.shell_counts(db, "core")
    before = measure()
    for i in range(8):
        req_svc.create_request(db, type_="feedback", title=f"more {i}", project_id="core")
        mem_svc.add_memory(
            db, text_body=f"published {i} for the count budget", project_id="core",
            status="published", auto_triage=False,
        )
    after = measure()
    assert len(before) == len(after), (
        f"statement count grew from {len(before)} to {len(after)} after 8 more rows"
    )

    def aggregates(table: str, statements: list[str]) -> list[str]:
        return [s for s in statements if "count(" in s.lower() and table in s.lower()]

    assert len(aggregates("requests", after)) >= 2, after
    assert aggregates("memory_shards", after), after


def test_each_measure_is_defined_once_with_exact_values(db):
    """GRPH-2143: one measure, one number. Home, the sidebar and the page a figure links to
    read these fields, so each is pinned to an exact value from known rows — and, where a page
    has its own read, to that page's number."""
    from app.models import Agent
    from app.services import items as items_svc
    from app.services import requests as req_svc
    from app.services import triage as triage_svc

    pid = "gr2143"
    from app.models import Project
    db.add(Project(id=pid, name="Counts", tag="CNT"))
    db.commit()

    made = [items_svc.create_item(db, title=f"m{i}", project_id=pid) for i in range(6)]
    for it in made[:2]:
        items_svc.update_item(db, it.id, status="in_progress")
    for it in made[2:5]:
        items_svc.update_item(db, it.id, status="blocked", blocker="waiting on legal sign-off")
    for i in range(3):
        req_svc.create_request(db, type_="feedback", title=f"q {i}", project_id=pid)
    for i in range(2):
        mem_svc.add_memory(db, text_body=f"candidate shard {i}", project_id=pid, status="candidate")
    mem_svc.add_memory(db, text_body="published shard one", project_id=pid,
                       status="published", auto_triage=False)
    now = dt.datetime.now(dt.timezone.utc)
    db.add(Agent(id="a-live", project_id=pid, number=1, label="live one", last_seen_at=now))
    db.add(Agent(id="a-gone", project_id=pid, number=2, label="gone one", last_seen_at=now - dt.timedelta(days=30)))
    db.commit()

    c = proj_svc.shell_counts(db, pid, include={"triage_waiting"})

    assert c["agents_online"] == 1  # the stale agent is registered, not online
    assert c["agents_online"] == c["live_agents"]
    assert c["blocked"] == 3
    assert c["in_progress"] == 2
    assert c["memory_to_review"] == 2 == c["review"]
    assert c["shards"] == 3
    assert c["code_nodes"] == 0
    # Waiting is the Triage page's own Needs-you count — the rows a person can act on now
    # (GRPH-3344) — not the "new requests" subset Home used to show. The three written-reason
    # blockers are Waiting on other work, not Needs you.
    feed = triage_svc.feed(db, pid)
    assert c["triage_waiting"] == feed["counts"]["needs_you"]
    assert c["triage_waiting"] >= 3  # three untriaged requests
    assert feed["counts"]["waiting"] >= 3  # the three written-reason blockers
    assert c["triage_new"] == 3


def _statements(db, fn):
    from sqlalchemy import event

    from app.db import engine

    seen: list[str] = []

    def hook(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", hook)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", hook)
    return seen


def test_the_shell_read_stays_flat_as_items_blockers_and_collisions_grow(db):
    """GRPH-2143 bounce: `triage_waiting` runs the Triage page's blocker and collision reads,
    which grow with the item count, and the shell fetches `/counts` on every route. So the
    default read must not compute it, and its statement count must not move when items,
    blockers, dependency links and colliding touchpoints are added. Sabotage: compute
    `triage_waiting` unconditionally in `shell_counts` and this fails."""
    from app.models import Project
    from app.services import items as items_svc

    pid = "gr2143b"
    db.add(Project(id=pid, name="Budget", tag="BUD"))
    db.commit()

    def seed(n: int, tag: str):
        made = [items_svc.create_item(db, title=f"{tag}{i}", project_id=pid,
                                      touchpoints=[f"src/{tag}/shared.py"])
                for i in range(n)]
        for it in made[: n // 2]:
            items_svc.update_item(db, it.id, status="blocked", blocker=made[-1].key)
        items_svc.update_item(db, made[-1].id, status="next")

    seed(4, "a")
    proj_svc.shell_counts(db, pid)  # warm the identity map
    before = _statements(db, lambda: proj_svc.shell_counts(db, pid))
    seed(30, "b")
    seed(30, "c")
    after = _statements(db, lambda: proj_svc.shell_counts(db, pid))
    assert len(before) == len(after), (
        f"the shell's counts read grew from {len(before)} to {len(after)} statements "
        f"after 60 more items, blockers and collisions")

    c = proj_svc.shell_counts(db, pid)
    assert "triage_waiting" not in c  # not asked for: absent, never a 0 or a null
    assert c["blocked"] == 2 + 15 + 15
    asked = proj_svc.shell_counts(db, pid, include={"triage_waiting"})
    from app.services import triage as triage_svc
    feed = triage_svc.feed(db, pid)
    assert asked["triage_waiting"] == feed["counts"]["needs_you"]
    assert feed["counts"]["waiting"] >= 32  # the written-reason blockers wait on other work


def test_the_counts_endpoint_includes_triage_waiting_only_when_asked(client, auth):
    plain = client.get("/api/projects/core/counts", headers=auth)
    assert plain.status_code == 200, plain.text
    assert "triage_waiting" not in plain.json()
    asked = client.get("/api/projects/core/counts?include=triage_waiting", headers=auth)
    assert asked.status_code == 200, asked.text
    assert isinstance(asked.json()["triage_waiting"], int)
    bad = client.get("/api/projects/core/counts?include=everything", headers=auth)
    assert bad.status_code == 422


def test_memory_and_shard_measures_match_the_pages_that_show_them(db):
    """GRPH-2209: the Memory badge (and Home's "to review") said 230 above a Memory page whose
    "Needs a decision" said 227, and Home's "Memory shards" said 1,866 beside Usage's per-project
    1,708. `memory_to_review` is now the Needs-a-decision queue's own count, and `shards` the
    set Usage counts — rejected shards excluded."""
    from app.models import Project

    pid = "gr2209"
    db.add(Project(id=pid, name="Counts 2209", tag="C29"))
    db.commit()
    for i in range(3):
        mem_svc.add_memory(db, text_body=f"candidate lesson number {i} about retries", project_id=pid,
                           status="candidate")
    mem_svc.add_memory(db, text_body="a published lesson about migrations", project_id=pid,
                       status="published", auto_triage=False)
    mem_svc.add_memory(db, text_body="a rejected lesson about nothing", project_id=pid,
                       status="rejected", auto_triage=False)
    # An auto-action the scorer published itself: `review` folds it in, no Memory queue's
    # "Needs a decision" does.
    auto = mem_svc.add_memory(db, text_body="an auto-published lesson about caching", project_id=pid,
                              status="published", auto_triage=False)
    auto.scoring_source = "trusted"
    db.commit()

    c = proj_svc.shell_counts(db, pid)
    queues = mem_svc.queue_counts(db, pid)
    assert queues["needs_decision"]["state"] == "ok"
    assert c["memory_to_review"] == queues["needs_decision"]["count"] == 3
    assert c["review"] == 4  # the legacy field still folds in the auto-action (AL-287)

    from sqlalchemy import func, select

    from app.models import MemoryShard
    # `usage.aggregate`'s per-project shard predicate, verbatim.
    usage_shards = db.scalar(select(func.count()).select_from(MemoryShard).where(
        MemoryShard.project_id == pid, MemoryShard.status != "rejected"))
    assert c["shards"] == usage_shards == 5


def _blocked_and_colliding(db, pid: str, tag: str):
    """A project whose Triage page waits on blockers and collisions but no requests."""
    from app.models import Project
    from app.services import items as items_svc

    db.add(Project(id=pid, name=f"Waiting {tag}", tag=tag))
    db.commit()
    made = [items_svc.create_item(db, title=f"{tag}{i}", project_id=pid,
                                  touchpoints=["src/shared/one.py"]) for i in range(4)]
    for it in made[:2]:
        items_svc.update_item(db, it.id, status="blocked", blocker="waiting on legal sign-off")
    for it in made[2:]:
        items_svc.update_item(db, it.id, status="next")
    return made


def test_triage_waiting_counts_what_needs_a_person_with_no_requests(db):
    """GRPH-2352 / GRPH-3344: the sidebar badge read 0 ("untriaged requests") above a Triage
    page saying 112 waiting. `triage_waiting` is the page's Needs-you number: the collision
    cluster is a person's to decide; the two written-reason blockers are Waiting on other
    work, not Needs you."""
    from app.services import triage as triage_svc

    pid = "gr2352a"
    _blocked_and_colliding(db, pid, "WTA")
    c = proj_svc.shell_counts(db, pid, include={"triage_waiting"})
    assert c["triage_new"] == 0
    feed = triage_svc.feed(db, pid)
    assert feed["counts"]["needs_you"] >= 1  # the collision cluster
    assert c["triage_waiting"] == feed["counts"]["needs_you"]
    assert feed["counts"]["waiting"] >= 2  # the two written-reason blockers


def test_the_shell_read_with_triage_waiting_is_bounded_once_held(db):
    """GRPH-2352: the shell now asks for `triage_waiting` on every route. A repeat read while
    nothing changed is a hit on the held count — the plain read plus exactly two statements
    (the request COUNT and the fingerprint), however many items, blockers and collisions the
    project holds. Sabotage: drop the hold (always recompute) and the extra statements grow
    with the page's blocker and collision reads."""
    from app.services import items as items_svc
    from app.services import triage as triage_svc

    pid = "gr2352b"
    made = _blocked_and_colliding(db, pid, "WTB")
    for i in range(30):
        it = items_svc.create_item(db, title=f"more{i}", project_id=pid,
                                   touchpoints=[f"src/more/{i % 3}.py"])
        if i % 2:
            items_svc.update_item(db, it.id, status="blocked", blocker=made[0].key)
    triage_svc.forget_held_waiting(pid)
    want = {"triage_waiting"}
    first = proj_svc.shell_counts(db, pid, include=want)  # computes and holds
    plain = _statements(db, lambda: proj_svc.shell_counts(db, pid))
    held = _statements(db, lambda: proj_svc.shell_counts(db, pid, include=want))
    assert len(held) == len(plain) + 2, (
        f"a held triage_waiting read made {len(held)} statements; the plain read makes "
        f"{len(plain)}")
    again = proj_svc.shell_counts(db, pid, include=want)
    assert again["triage_waiting"] == first["triage_waiting"] == triage_svc.feed(db, pid)["counts"]["needs_you"]


def test_the_held_waiting_count_moves_when_its_sources_do(db, monkeypatch):
    """A held number is a fresh number: an item change, a new request, or the hold running
    out all give the Triage page's count again, never the old one."""
    from app.services import items as items_svc
    from app.services import requests as req_svc
    from app.services import triage as triage_svc

    pid = "gr2352c"
    _blocked_and_colliding(db, pid, "WTC")
    triage_svc.forget_held_waiting(pid)
    want = {"triage_waiting"}

    def page() -> int:
        return triage_svc.feed(db, pid)["counts"]["needs_you"]

    before = proj_svc.shell_counts(db, pid, include=want)["triage_waiting"]
    assert before == page()
    # A question handed to a person is Needs you; answering it takes it out again (GRPH-3344).
    from app.services import waits as waits_svc

    q = items_svc.create_item(db, project_id=pid, title="which?", status="blocked",
                              question="which?", options=["a", "b"])
    q.decision = {**q.decision, "needs_person_at": "2026-12-29T10:00:00+00:00"}
    db.commit()
    assert proj_svc.shell_counts(db, pid, include=want)["triage_waiting"] == page() == before + 1
    waits_svc.answer_wait(db, q.id, choice="a")
    assert proj_svc.shell_counts(db, pid, include=want)["triage_waiting"] == page() == before

    req_svc.create_request(db, type_="feedback", title="new one", project_id=pid)
    assert proj_svc.shell_counts(db, pid, include=want)["triage_waiting"] == page()

    # The hold expires whatever the fingerprint says: put a stale number in and age it out.
    clock = [1_000_000.0]
    monkeypatch.setattr(triage_svc, "_monotonic", lambda: clock[0])
    triage_svc.forget_held_waiting(pid)
    proj_svc.shell_counts(db, pid, include=want)
    key, at, rest = triage_svc._held[pid]
    triage_svc._held[pid] = (key, at, rest + 50)
    assert proj_svc.shell_counts(db, pid, include=want)["triage_waiting"] == page() + 50
    clock[0] += triage_svc.WAITING_HOLD_SECONDS
    assert proj_svc.shell_counts(db, pid, include=want)["triage_waiting"] == page()
