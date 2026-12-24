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
