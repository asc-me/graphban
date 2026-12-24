"""GRPH-2803: a batch is budgeted by the uncompressed body, which is what the console
charges. A 429 halves the next batch, and a run of them is shown as a hold."""
from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.models import SyncProject
from app.services import project_sync_flush as flush
from app.services import project_sync_payload as payload
from app.services import project_sync_admin as admin
from tests.project_sync_fake import FakeConsole
from tests.test_project_sync_flush import (  # noqa: F401 — `db` is a fixture
    BYTE_BUDGET, DUE, T0, _Box, _dirty, _item, _row, db,
)


@pytest.fixture(autouse=True)
def _runtime():
    flush.reset_runtime()
    yield
    flush.reset_runtime()


class Ceiling(FakeConsole):
    """Answers 429 to any entity push whose uncompressed body is over ``limit``."""

    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit
        self.sizes: list[int] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/sync/project-entities":
            size = len(gzip.decompress(request.content))
            self.sizes.append(size)
            if size > self.limit:
                return self._respond(429, headers={"Retry-After": "60"})
        return super().handle(request)


def _items(db, count: int, chars: int):
    items = []
    for n in range(count):
        item = _item(db, f"big {n}")
        item.description = "a" * chars  # compresses to almost nothing
        db.commit()
        _dirty(db, item, T0)
        items.append(item)
    return items


def _drain(box, items, passes: int = 60):
    for n in range(passes):
        box.at(DUE + timedelta(minutes=20 * n))  # past any backoff
        if all(_row(box.db, item) is None for item in items):
            return
    raise AssertionError(f"the queue did not empty: {box.fake.sizes}")


def test_a_batch_is_capped_by_its_uncompressed_size(db):
    box = _Box(db, Ceiling(10**9))
    items = _items(db, 12, 100_000)
    records = [payload.entity(db, "item", item.key) for item in items]
    assert flush.body_size(records) > 1024 * 1024
    assert len(gzip.compress(json.dumps(records).encode())) < BYTE_BUDGET
    assert box.at(DUE) >= 1
    assert box.fake.sizes and max(box.fake.sizes) <= BYTE_BUDGET
    # The ledger is in the same measure: one minute spends no more than the budget.
    assert sum(box.fake.sizes) <= BYTE_BUDGET
    assert sum(size for _, size in box.state.sent) == sum(box.fake.sizes)


def test_the_size_summed_per_record_is_the_size_sent(db):
    items = _items(db, 3, 10)
    records = [payload.entity(db, "item", item.key) for item in items]
    ready = [(("item", r["id"]), r["version"], r) for r in records]
    exact = flush.body_size(records)
    flush.set_budget(exact, 30)
    assert len(flush._afford(ready, flush.FlushState(), DUE)) == 3
    flush.set_budget(exact - 1, 30)
    assert len(flush._afford(ready, flush.FlushState(), DUE)) == 2


def test_an_entity_over_the_budget_on_its_own_parks(db):
    box = _Box(db, Ceiling(10**9))
    (big,) = _items(db, 1, BYTE_BUDGET)
    assert box.at(DUE) == 0
    assert _row(db, big).parked_reason == "too_large"
    assert box.fake.sizes == []


def test_a_console_ceiling_under_the_budget_still_drains(db):
    box = _Box(db, Ceiling(30_000))
    items = _items(db, 8, 10_000)
    _drain(box, items)
    assert box.fake.sizes[0] > 30_000
    assert len(box.fake.entities(box.cloud_id)) == 8


def test_five_429s_in_a_row_are_reported_by_both_status_reads(client, auth, db):
    box = _Box(db, Ceiling(0))
    items = _items(db, 2, 10)

    def status():
        db.expire_all()
        answer = client.get("/api/sync/status", headers=auth)
        assert answer.status_code == 200, answer.text
        return {p["project_id"]: p for p in answer.json()["projects"]}["core"]

    for n in range(4):
        box.at(DUE + timedelta(minutes=20 * n))
    assert status()["held_by"] is None and status()["rate_limit"] is None
    box.at(DUE + timedelta(minutes=80))
    assert status()["held_by"] == "rate_limit"
    assert status()["rate_limit"] == {"count": 5, "retry_after": 60}
    view = admin.project_view(db, "core")
    assert view["held_by"] == "rate_limit" and view["rate_limit"]["count"] == 5
    # One accepted push ends the run.
    box.fake.limit = 10**9
    _drain(box, items)
    assert status()["held_by"] is None
    assert db.get(SyncProject, "core").rate_limit_count == 0


def test_a_retry_after_is_reported_by_a_worker_that_did_not_flush(db):
    box = _Box(db, FakeConsole())
    _items(db, 1, 10)
    box.fake.retry_after_once(600)
    now = datetime.now(timezone.utc)
    box.at(now)  # the hold lands in ``box.state``, not the process state status reads
    assert flush.box_hold(now) is None
    assert admin.project_view(db, "core")["held_by"] == "retry_after"
