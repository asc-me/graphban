"""The installation record (GRPH-2845, GRPH-P136 "The installation" — fields the box keeps)."""
from __future__ import annotations

import uuid

import pytest

from app.db import SessionLocal
from app.models import Installation
from app.services import projects as svc


def _id() -> str:
    return "ins_t" + uuid.uuid4().hex[:10]


def test_a_response_that_omits_shelf_is_unknown_and_not_forge():
    iid = _id()
    with SessionLocal() as db:
        svc.cache_catalog_row(db, {"id": iid, "connector": "github", "account_label": "acme",
                                   "grants": [{"project_id": "p1",
                                               "repo_url": "https://github.com/Acme/App.git"}]})
        db.commit()
    with SessionLocal() as db:
        inst = db.get(Installation, iid)
        assert inst.shelf is None  # nothing invented on the row
        view = svc.installation_view(inst)
        assert view["shelf"] == "unknown"
        assert view["holder"] == "unknown"
        assert view["grants"] == [{"project_id": "p1", "repo_url": "github.com/acme/app",
                                   "reach": "unknown"}]


def test_saving_an_unknown_connector_is_refused_naming_it():
    with SessionLocal() as db:
        before = db.query(Installation).count()
        with pytest.raises(svc.UnknownConnector, match="jira"):
            svc.save_installation(db, connector="jira", shelf="forge")
        assert db.query(Installation).count() == before


def test_a_pulled_unknown_connector_is_kept_and_shown_unsupported():
    iid = _id()
    with SessionLocal() as db:
        svc.cache_catalog_row(db, {"id": iid, "connector": "jira", "shelf": "tracker",
                                   "holder": "org"})
        db.commit()
        view = svc.installation_view(db.get(Installation, iid))
    assert view["connector"] == "jira" and view["shelf"] == "tracker"
    assert view["supported"] is False


def test_local_save_keeps_every_field_and_the_holding_deployment():
    with SessionLocal() as db:
        inst = svc.save_installation(
            db, connector="github", shelf="forge", account_label="acme",
            permissions=["contents:write", "checks:read"], key_fingerprint="SHA256:abc",
            grants=[{"project_id": "p1", "repo_url": "git@github.com:Acme/App",
                     "reach": "reachable"}])
        db.commit()
        view = svc.installation_view(inst)
    assert view["holder"] == "box" and view["holder_deployment_id"]
    assert view["permissions"] == ["contents:write", "checks:read"]
    assert view["key_fingerprint"] == "SHA256:abc"
    assert view["grants"][0] == {"project_id": "p1", "repo_url": "github.com/acme/app",
                                 "reach": "reachable"}
    assert view["holders"] == ["box"]


def test_local_copy_names_both_holders():
    with SessionLocal() as db:
        inst = svc.save_installation(db, connector="gitlab", shelf="forge", holder="org",
                                     local_copy=True)
        db.commit()
        view = svc.installation_view(inst)
    assert view["holder_deployment_id"] is None
    assert view["holders"] == ["org", "box"]


def test_local_copy_without_the_org_holding_is_refused():
    with SessionLocal() as db:
        with pytest.raises(ValueError, match="local_copy"):
            svc.save_installation(db, connector="github", shelf="forge", local_copy=True)


@pytest.mark.parametrize("field,value", [("shelf", "garage"), ("holder", "nobody")])
def test_a_local_save_refuses_an_unknown_shelf_or_holder(field, value):
    kwargs = {"connector": "origin", "shelf": "forge", field: value}
    with SessionLocal() as db:
        with pytest.raises(ValueError, match=field):
            svc.save_installation(db, **kwargs)


def test_a_bad_reach_on_a_pulled_grant_reads_unknown():
    _fields, grants = svc.installation_fields_from_catalog(
        {"id": "x", "connector": "github", "grants": [{"project_id": "p", "reach": "maybe"}]})
    assert grants == [{"project_id": "p", "repo_url": "", "reach": "unknown"}]


def test_pulling_the_same_row_again_replaces_it_and_keeps_one_grant():
    iid = _id()
    row = {"id": iid, "connector": "github", "shelf": "forge", "holder": "org",
           "grants": [{"project_id": "p1", "repo_url": "github.com/acme/app"},
                      {"project_id": "p2", "repo_url": "github.com/acme/web"}]}
    with SessionLocal() as db:
        svc.cache_catalog_row(db, row)
        db.commit()
    with SessionLocal() as db:
        svc.cache_catalog_row(db, {**row, "grants": [
            {"project_id": "p1", "repo_url": "github.com/acme/app", "reach": "reachable"}]})
        db.commit()
    with SessionLocal() as db:
        view = svc.installation_view(db.get(Installation, iid))
    assert view["grants"] == [{"project_id": "p1", "repo_url": "github.com/acme/app",
                               "reach": "reachable"}]


def test_a_pull_silent_about_the_local_copy_leaves_the_box_its_own():
    with SessionLocal() as db:
        inst = svc.save_installation(db, connector="github", shelf="forge", holder="org",
                                     local_copy=True)
        db.commit()
        iid = inst.id
    with SessionLocal() as db:
        svc.cache_catalog_row(db, {"id": iid, "connector": "github", "shelf": "forge",
                                   "holder": "org"})
        db.commit()
        assert svc.installation_view(db.get(Installation, iid))["holders"] == ["org", "box"]
        # the org is no longer the holder: what the box kept is not "a copy" any more
        svc.cache_catalog_row(db, {"id": iid, "connector": "github", "shelf": "forge",
                                   "holder": "box", "holder_deployment_id": "dep_other",
                                   "local_copy": True})
        db.commit()
        view = svc.installation_view(db.get(Installation, iid))
    assert view["local_copy"] is False and view["holders"] == ["box"]
    assert view["holder_deployment_id"] == "dep_other"


def test_a_connector_name_longer_than_any_known_one_is_still_stored():
    iid = _id()
    name = "some-connector-a-newer-console-knows-" + "x" * 80
    with SessionLocal() as db:
        svc.cache_catalog_row(db, {"id": iid, "connector": name, "shelf": "destination"})
        db.commit()
        view = svc.installation_view(db.get(Installation, iid))
    assert view["connector"] == name and view["supported"] is False
    assert Installation.__table__.c.connector.type.length is None


# ---- part 7: a row whose connector this box does not know (GRPH-2848) ------------------------

ROUTE = "/api/settings/installations"


def _cache_unsupported(connector: str = "jira") -> str:
    iid = _id()
    with SessionLocal() as db:
        svc.cache_catalog_row(db, {"id": iid, "connector": connector, "shelf": "tracker",
                                   "holder": "org", "account": "acme", "base_hash": "h1"})
        db.commit()
    return iid


def test_an_unsupported_row_is_labelled_and_read_only_and_a_known_one_is_not():
    iid = _cache_unsupported()
    with SessionLocal() as db:
        view = svc.installation_view(db.get(Installation, iid))
        known = svc.installation_view(svc.save_installation(db, connector="github",
                                                            shelf="forge"))
        db.rollback()
    assert view["read_only"] is True
    assert view["unsupported_label"] == "a connector this version does not support"
    assert known["read_only"] is False and known["unsupported_label"] is None


def test_a_local_save_over_an_unsupported_row_is_refused_and_the_row_is_unchanged():
    iid = _cache_unsupported()
    with SessionLocal() as db:
        with pytest.raises(svc.ReadOnlyInstallation, match="jira"):
            # Naming a connector the box DOES know must not turn the row into one.
            svc.save_installation(db, connector="github", shelf="forge",
                                  account_label="mine", installation_id=iid)
        db.rollback()
    with SessionLocal() as db:
        inst = db.get(Installation, iid)
        assert (inst.connector, inst.shelf, inst.account_label, inst.base_hash) == \
            ("jira", "tracker", "acme", "h1")


def test_the_route_refuses_an_unknown_connector_naming_it_and_writes_nothing(client, auth):
    with SessionLocal() as db:
        before = db.query(Installation).count()
    r = client.post(ROUTE, json={"connector": "trello", "shelf": "tracker"}, headers=auth)
    assert r.status_code == 422, r.text
    assert "trello" in r.json()["detail"]
    with SessionLocal() as db:
        assert db.query(Installation).count() == before


def test_the_route_refuses_saving_over_an_unsupported_row(client, auth):
    iid = _cache_unsupported("confluence")
    r = client.post(ROUTE, json={"connector": "github", "shelf": "forge",
                                 "installation_id": iid}, headers=auth)
    assert r.status_code == 409, r.text
    assert "confluence" in r.json()["detail"]
    assert r.json()["rule_id"] == "installation.unsupported_read_only"
    with SessionLocal() as db:
        assert db.get(Installation, iid).connector == "confluence"


def test_the_route_saves_a_known_connector_and_the_page_shows_the_unsupported_row(client, auth):
    iid = _cache_unsupported("slack")
    r = client.post(ROUTE, json={"connector": "gitlab", "shelf": "forge",
                                 "account_label": "acme-gl"}, headers=auth)
    assert r.status_code == 200, r.text
    page = client.get(ROUTE, headers=auth).json()
    rows = {v["id"]: v for shelf in page["shelves"].values() for v in shelf}
    rows.update({v["id"]: v for v in page["other"]})
    assert rows[iid]["read_only"] is True
    assert rows[iid]["unsupported_label"] == svc.UNSUPPORTED_LABEL
    saved = [v for v in rows.values() if v["account_label"] == "acme-gl"]
    assert saved and saved[0]["read_only"] is False
