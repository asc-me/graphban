"""Renewing an idle key keeps every limit the old key had (GRPH-3416)."""
from datetime import timedelta

from sqlalchemy import inspect

from app.db import SessionLocal
from app.models import ApiKey, utcnow

ALEX = "alex@ascme-labs.com"

# Columns that limit what a key may do: the successor must carry each one over.
CARRIED = {
    "project_id", "scopes", "roles", "tool_tiers", "fleet_wave", "origin", "posture",
    "prd_id", "review_seat_id", "review_item_id", "arbiter_seat_id",
    "arbiter_question_id", "spec_review_seat_id", "spec_review_slug", "base_url", "expires_at", "name", "minted_by_key_id",
    "build_only", "negotiation_id", "negotiation_side", "negotiation_round",
}
# Columns that are per-key identity or lifecycle state, so are set fresh on the successor.
FRESH = {
    "id", "user_id", "prefix", "hashed_key", "last_used", "created_at", "revoked",
    "revoked_at", "revoked_act", "revoked_by", "session_id", "owner_kind", "owner_id",
    "successor_id", "idle_notice_at", "adoption_error", "adoption_failed_at",
    "adopts_key_id", "revoked_by_user_id", "unowned_idle_from",
    "arbiter_watcher",  # never renewed: only a session-owned key renews (GRPH-3426)
}


def _login(client):
    r = client.post("/api/auth/login", json={"email": ALEX, "password": "graphban",
                                             "machine_id": "gbm_lim", "label": "lim"})
    assert r.status_code == 200, r.text
    return r.json()


def test_every_column_is_classified_as_carried_or_fresh():
    cols = {c.key for c in inspect(ApiKey).mapper.column_attrs}
    unclassified = cols - CARRIED - FRESH
    assert not unclassified, (
        f"new ApiKey column(s) {sorted(unclassified)}: carry them over in renew_idle_key "
        "and add to CARRIED, or add to FRESH if per-key state")


def test_renewal_carries_every_limiting_column(client):
    tok = _login(client)
    h = {"Authorization": f"Bearer {tok['access_token']}"}
    r = client.post("/api/api-keys", json={"name": "drain", "origin": "gban_setup",
                                           "project_id": "core"}, headers=h)
    assert r.status_code == 201, r.text
    key = r.json()
    with SessionLocal() as db:
        db.query(ApiKey).filter(ApiKey.id == key["id"]).update({
            "last_used": utcnow() - timedelta(hours=30), "fleet_wave": "w1",
            "prd_id": "PRD-1", "review_seat_id": "seat1", "review_item_id": "GRPH-1",
            "arbiter_seat_id": "seat2", "arbiter_question_id": "q1",
            "spec_review_seat_id": "seat3", "spec_review_slug": "auth-flow",
            "minted_by_key_id": "key-that-asked", "build_only": True})
        db.commit()
    r = client.post("/api/api-keys/renew", json={"key": key["plaintext"]}, headers=h)
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        old, new = db.get(ApiKey, key["id"]), db.get(ApiKey, r.json()["id"])
        for col in sorted(CARRIED):
            assert getattr(new, col) == getattr(old, col), col
