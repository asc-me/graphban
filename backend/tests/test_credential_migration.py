"""Every existing key becomes a row, and step 0 dies with it (PRD-25 S6, GRPH-512).

The migration's whole claim is **dedupe on content**, and the two ways to get it wrong are
opposite: merging two credentials that only look alike, or splitting one that is genuinely
shared. Both produce a plausible-looking result, so both need their own test.

**`test_step_0_is_gone` is the one that makes this slice real.** Everything else could ship
with resolution still reading the blob, and nothing would fail — the migrated pointers would
simply never be consulted, and the deployment would keep running on configuration the whole PRD
was built to replace.

The grill amended two things this file pins against the ticket's original text: the legacy blob
is NOT deleted here, and a malformed entry is skipped rather than aborting the run.
"""
from __future__ import annotations

import pytest

from app.models import Credential, DeploymentConfig, PlatformConfig, Project
from app.security import secrets
from app.services import credential_migration as mig
from app.services import platform as platform_svc


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(autouse=True)
def _clean(db):
    """The seed ships projects with their own provider blobs; this suite states its own."""
    for cfg in db.query(PlatformConfig).all():
        cfg.providers = {}
        cfg.active_chat_provider = ""
    db.query(Credential).delete()
    db.query(DeploymentConfig).delete()
    for p in db.query(Project).all():
        p.credential_id = None
        p.model_override = ""
        p.credential_migrated = False
    db.commit()


def _project(db, pid, providers=None):
    """A project configured the OLD way — blob AND `active_chat_provider`.

    **Setting `active_chat_provider` is what makes these fixtures real.** `collect_entries`
    marks an entry active only when it equals `active_chat_provider`, and only the active
    entry claims the project's pointer — a blob without it never pointed anywhere. (The
    legacy resolver `_chat_params`, removed in GRPH-3309, read it the same way.) The initial
    version of this file omitted it, and `test_step_0_is_gone` consequently passed with step
    0 fully restored — it was asserting a difference that could not exist. Found by that
    sabotage surviving.
    """
    if db.get(Project, pid) is None:
        db.add(Project(id=pid, name=pid.upper(), tag=pid.upper()[:6]))
        db.commit()
    cfg = platform_svc.get_config(db, pid)
    cfg.providers = providers or {}
    cfg.active_chat_provider = next(iter(providers), "") if providers else ""
    db.commit()
    return pid


def _blob(kind="anthropic", *, url="", key="sk-live", model="claude-x"):
    return {kind: {"base_url": url, "api_key": secrets.encrypt(key) if key else "",
                   "chat_model": model}}


# ---- the one that makes the slice real -----------------------------------------------------


def test_step_0_is_gone(db):
    """THE POINT. With a legacy blob present and NO credential pointer, resolution must not
    fall back to the blob.

    Every other test here passes with step 0 still in place — the migration would create rows
    nothing ever consults, and the deployment would keep running on the configuration this PRD
    exists to replace.
    """
    _project(db, "p1", _blob("ollama", url="http://legacy:11434", model="llama3.1:8b"))

    resolved = platform_svc.resolve_chat(db, "p1")

    assert resolved.source != "legacy", "resolution still reads the legacy blob"
    assert resolved.provider_id == "stub", (
        f"got {resolved.provider_id!r} from somewhere — the blob is still being consulted"
    )


# ---- dedupe on content ---------------------------------------------------------------------


def test_two_projects_with_the_same_key_collapse_to_one_credential(db):
    _project(db, "p1", _blob(key="sk-shared"))
    _project(db, "p2", _blob(key="sk-shared"))

    report = mig.migrate(db)

    assert report["credentials_created"] == 1
    assert db.get(Project, "p1").credential_id == db.get(Project, "p2").credential_id


def test_two_independently_encrypted_copies_of_the_same_key_collapse(db, monkeypatch):
    """THE CALL. Fernet is non-deterministic. `_identity` used to compare the stored
    blob, so the collapse test above only passed because encryption is off by default
    — encrypt is a no-op and the ciphertexts are identical. Turning the key on, with
    no source change, split one shared secret into two credentials (GRPH-512 bounce).
    """
    from app.config import settings
    from app.security import secrets as sec

    monkeypatch.setattr(settings, "secret_encryption_key", "unit-test-encryption-key")
    sec._fernet.cache_clear()

    _project(db, "p1", _blob(key="sk-shared"))
    _project(db, "p2", _blob(key="sk-shared"))
    stored = [
        platform_svc.get_config(db, pid).providers["anthropic"]["api_key"]
        for pid in ("p1", "p2")
    ]
    assert stored[0] != stored[1], "precondition: two encrypts of the same secret must differ"
    assert stored[0].startswith("enc::")

    report = mig.migrate(db)

    assert report["credentials_created"] == 1, (
        f"created {report['credentials_created']} — ciphertext was compared, not plaintext"
    )
    assert db.get(Project, "p1").credential_id == db.get(Project, "p2").credential_id
    sec._fernet.cache_clear()


def test_two_projects_with_DIFFERENT_keys_stay_two_credentials(db):
    """The opposite error, and just as plausible-looking: merging two credentials that only
    share a provider kind would hand one project another project's key."""
    _project(db, "p1", _blob(key="sk-one"))
    _project(db, "p2", _blob(key="sk-two"))

    report = mig.migrate(db)

    assert report["credentials_created"] == 2
    assert db.get(Project, "p1").credential_id != db.get(Project, "p2").credential_id


def test_endpoints_that_differ_only_cosmetically_are_the_same_credential(db):
    """Trailing slash, default port, host case. Three spellings of one endpoint must not
    become three credentials each holding the same key."""
    _project(db, "p1", _blob("ollama", url="https://Host.Example:443/v1/", key="k"))
    _project(db, "p2", _blob("ollama", url="https://host.example/v1", key="k"))

    assert mig.migrate(db)["credentials_created"] == 1


def test_paths_are_case_sensitive_and_do_not_merge(db):
    """Path case is preserved on purpose — folding it would merge two genuinely different
    endpoints into one credential."""
    _project(db, "p1", _blob("ollama", url="https://h/v1/Alpha", key="k"))
    _project(db, "p2", _blob("ollama", url="https://h/v1/alpha", key="k"))

    assert mig.migrate(db)["credentials_created"] == 2


# ---- models are not a conflict --------------------------------------------------------------


def test_a_shared_key_with_different_models_becomes_one_credential_and_an_override(db):
    _project(db, "p1", _blob(key="sk-shared", model="claude-big"))
    _project(db, "p2", _blob(key="sk-shared", model="claude-big"))
    _project(db, "p3", _blob(key="sk-shared", model="claude-cheap"))

    report = mig.migrate(db)

    assert report["credentials_created"] == 1
    cred = db.query(Credential).one()
    # The most common model becomes the credential's own, so the FEWEST overrides are created.
    assert cred.model == "claude-big"
    assert db.get(Project, "p3").model_override == "claude-cheap"
    assert db.get(Project, "p1").model_override == ""
    assert report["overrides"] == 1


def test_the_model_tie_break_is_deterministic():
    """"Most common" alone is not a function. With two models at equal frequency the output
    would depend on row order, and a migration that is not reproducible cannot be reasoned
    about or re-run."""
    assert mig.choose_model(["b", "a"]) == "a"
    assert mig.choose_model(["a", "b"]) == "a"
    assert mig.choose_model(["b", "b", "a"]) == "b"


# ---- what the grill amended -----------------------------------------------------------------


def test_the_legacy_blob_survives_the_migration(db):
    """AMENDED FROM THE TICKET, which said blob deletion commits in the same transaction.
    Deleting the only copy of the old configuration in the same breath as writing the new one
    is what makes a bad migration unrecoverable. Nothing reads it after S6; a later migration
    removes it."""
    _project(db, "p1", _blob(key="sk-live"))

    mig.migrate(db)

    assert platform_svc.get_config(db, "p1").providers != {}, (
        "the legacy blob was deleted — there is now no copy of the old configuration"
    )


def test_a_malformed_entry_is_skipped_and_reported_not_aborted(db):
    """One bad blob must not block the upgrade, leaving the operator with no working
    deployment and no way in to fix the row that caused it."""
    _project(db, "p1", {"anthropic": "not-a-dict"})
    _project(db, "p2", _blob(key="sk-good"))

    report = mig.migrate(db)

    assert report["credentials_created"] == 1, "a good entry was lost with the bad one"
    assert any(s.get("why") for s in report["skipped"]), "the skip was not reported"
    assert db.get(Project, "p2").credential_id is not None


# ---- state, labels, default -----------------------------------------------------------------


def test_migrated_credentials_start_pending_not_valid(db):
    """A key that worked when it was saved may not work now, and this migration has no
    evidence either way."""
    _project(db, "p1", _blob(key="sk-live"))

    mig.migrate(db)

    assert db.query(Credential).one().state == "pending_validation"


def test_labels_disambiguate_only_when_they_have_to(db):
    """Same-kind-different-key is the only case needing one, since identical entries have
    already collapsed — so the common case keeps a clean name."""
    _project(db, "p1", _blob(key="sk-one"))
    _project(db, "p2", _blob(key="sk-two"))

    mig.migrate(db)

    labels = sorted(c.label for c in db.query(Credential).all())
    assert labels == ["anthropic", "anthropic (2)"]


def test_the_default_is_the_most_referenced_and_says_why(db):
    """A heuristic that picks wrong on some deployments — so it is reported with the count
    that decided it, rather than chosen silently."""
    _project(db, "p1", _blob(key="sk-shared"))
    _project(db, "p2", _blob(key="sk-shared"))
    _project(db, "p3", _blob(key="sk-lonely"))

    report = mig.migrate(db)

    shared = db.get(Project, "p1").credential_id
    assert report["default_credential_id"] == shared
    assert "2" in report["default_chosen_because"]
    assert db.get(DeploymentConfig, "").default_credential_id == shared


def test_running_it_twice_does_not_duplicate(db):
    """Idempotent by construction: a project that already has a pointer is not migrated again,
    so a re-run after a partial failure reconciles rather than doubling."""
    _project(db, "p1", _blob(key="sk-live"))

    first = mig.migrate(db)
    second = mig.migrate(db)

    assert first["credentials_created"] == 1
    assert second["credentials_created"] == 0
    assert db.query(Credential).count() == 1


def test_a_blank_entry_is_not_a_credential(db):
    """The old table let you save a row with neither key nor endpoint. That was never usable
    and must not become a credential."""
    _project(db, "p1", {"anthropic": {"base_url": "", "api_key": "", "chat_model": "x"}})

    assert mig.migrate(db)["credentials_created"] == 0


# ---- the migrated deployment actually resolves ----------------------------------------------


def test_after_migrating_a_project_resolves_through_its_new_pointer(db):
    """The end-to-end claim: configuration that used to resolve via step 0 still resolves,
    now through the pointer. Without this the migration could create perfect rows that
    resolution ignores."""
    _project(db, "p1", _blob(key="sk-live", model="claude-x"))

    mig.migrate(db)
    resolved = platform_svc.resolve_chat(db, "p1")

    assert resolved.source == "project"
    assert resolved.credential_id == db.get(Project, "p1").credential_id
    assert resolved.model == "claude-x"


# ---- a blob with more than one entry (GRPH-539) ---------------------------------------------


def test_the_pointer_follows_active_chat_provider_not_iteration_order(db):
    """FOUND IN PRODUCTION, not by a test. This is the case none of the fifteen above covered.

    A project's blob can hold several configured providers while `active_chat_provider` names
    the one in use. The first version assigned `credential_id` for every group a project
    appeared in, so it was written once per entry and whichever came LAST won.

    On the reference deployment that pointed an ollama-configured project at an xai credential
    — with an ollama model override — so its calls asked x.ai for a qwen model. Nothing failed
    at migration time; it failed at the first chat request.
    """
    _project(db, "p1", {
        # Deliberately ordered so the WRONG answer is the last one written.
        "ollama": {"base_url": "http://ollama:11434", "api_key": "", "chat_model": "qwen"},
        "xai": {"base_url": "", "api_key": secrets.encrypt("sk-xai"), "chat_model": "grok"},
    })
    cfg = platform_svc.get_config(db, "p1")
    cfg.active_chat_provider = "ollama"
    db.commit()

    mig.migrate(db)

    pointed = db.get(Credential, db.get(Project, "p1").credential_id)
    assert pointed.kind == "ollama", (
        f"the project was using ollama and now points at a {pointed.kind} credential"
    )


def test_an_inactive_entry_still_becomes_a_credential(db):
    """It is a real key somebody saved — it simply is not what this project was using. Losing
    it would mean the migration discarded configuration, which is the one thing it must not do.
    """
    _project(db, "p1", {
        "ollama": {"base_url": "http://ollama:11434", "api_key": "", "chat_model": "qwen"},
        "xai": {"base_url": "", "api_key": secrets.encrypt("sk-xai"), "chat_model": "grok"},
    })
    cfg = platform_svc.get_config(db, "p1")
    cfg.active_chat_provider = "ollama"
    db.commit()

    mig.migrate(db)

    kinds = sorted(c.kind for c in db.query(Credential).all())
    assert kinds == ["ollama", "xai"], f"an entry was discarded: {kinds}"


def test_an_inactive_entry_does_not_create_a_spurious_override(db):
    """The credential's model is chosen from the projects USING it. An inactive entry's model
    says what a project would use if it switched, and letting it win would create an override
    for every project that is actually using the thing."""
    _project(db, "p1", {
        "ollama": {"base_url": "http://o:11434", "api_key": "", "chat_model": "qwen"},
    })
    _project(db, "p2", {
        "ollama": {"base_url": "http://o:11434", "api_key": "", "chat_model": "qwen"},
        "xai": {"base_url": "", "api_key": secrets.encrypt("k"), "chat_model": "grok"},
    })
    for pid in ("p1", "p2"):
        platform_svc.get_config(db, pid).active_chat_provider = "ollama"
    db.commit()

    mig.migrate(db)

    assert db.get(Project, "p1").model_override == ""
    assert db.get(Project, "p2").model_override == ""


def test_repair_path_pointer_follows_active_not_the_reused_credential(db):
    """THE CALL the bounce found. First-run create-path is pinned. Repair is: credentials
    already exist, migrate joins them. Every reuse fixture is a single-entry blob, so
    last-writer-wins on a two-entry repair was unobservable (GRPH-539 bounce).

    p1 migrates ollama-only (creates the ollama row). p2 then has xai (active) plus an
    ollama entry matching p1. The reuse path must not claim p2's pointer.
    """
    _project(db, "p1", {
        "ollama": {"base_url": "http://o:11434", "api_key": "", "chat_model": "qwen"},
    })
    mig.migrate(db)
    ollama_id = db.get(Project, "p1").credential_id
    assert ollama_id

    # xai first so the ollama reuse is the LAST group written — last-wins is the defect.
    _project(db, "p2", {
        "xai": {"base_url": "", "api_key": secrets.encrypt("sk-xai"), "chat_model": "grok"},
        "ollama": {"base_url": "http://o:11434", "api_key": "", "chat_model": "qwen"},
    })
    platform_svc.get_config(db, "p2").active_chat_provider = "xai"
    db.commit()

    mig.migrate(db)

    pointed = db.get(Credential, db.get(Project, "p2").credential_id)
    assert pointed is not None and pointed.kind == "xai", (
        f"p2 was using xai and now points at {getattr(pointed, 'kind', None)} — "
        "the reuse path claimed the pointer from the inactive ollama entry"
    )
    assert db.get(Project, "p2").credential_id != ollama_id


# ---- dedupe against what already exists (GRPH-545) -------------------------------------------


def test_a_later_run_reuses_an_existing_identical_credential(db):
    """FOUND IN PRODUCTION, after GRPH-539's repair.

    Dedupe was batch-local: `plan_migration` grouped the entries it was handed, and `migrate`
    handed it only projects WITHOUT a pointer. So a project migrated on a later run never saw
    the credential that already matched it, and got a fresh one.

    On the reference deployment that produced two ollama rows with the same endpoint and the
    same key. Nothing broke — every project resolved correctly — which is exactly why it
    survived. It defeats the property the migration exists to provide: D-a's whole argument is
    that a shared key must be ONE row, or rotating it becomes two edits and one gets forgotten.
    """
    # p1 migrates first. p2 is configured AFTERWARDS — which is both the natural case (a
    # project added later) and what GRPH-539's repair produced (a pointer cleared so the fixed
    # migration could redo it).
    _project(db, "p1", _blob("ollama", url="http://o:11434", key="", model="mistral"))
    mig.migrate(db)
    first = db.get(Project, "p1").credential_id

    _project(db, "p2", _blob("ollama", url="http://o:11434", key="", model="qwen"))
    mig.migrate(db)

    assert db.query(Credential).count() == 1, (
        "a second run created a duplicate of a credential that already existed"
    )
    assert db.get(Project, "p2").credential_id == first


def test_the_reused_credentials_model_decides_the_override(db):
    """The override is relative to the EXISTING credential's model, not the one this batch
    would have chosen on its own — otherwise a project reusing a credential gets an override
    computed against a model nothing is set to."""
    _project(db, "p1", _blob("ollama", url="http://o:11434", key="", model="mistral"))
    mig.migrate(db)

    _project(db, "p2", _blob("ollama", url="http://o:11434", key="", model="qwen"))
    mig.migrate(db)

    cred = db.query(Credential).one()
    assert cred.model == "mistral", "the existing credential was restyled by a later run"
    assert db.get(Project, "p2").model_override == "qwen"


def test_a_genuinely_different_key_still_becomes_its_own_credential(db):
    """The opposite error, and just as plausible: matching on kind alone would collapse two
    real keys into one and hand a project someone else's."""
    _project(db, "p1", _blob(key="sk-one"))
    mig.migrate(db)

    _project(db, "p2", _blob(key="sk-two"))
    mig.migrate(db)

    assert db.query(Credential).count() == 2


# ---- the report counts what it WROTE (GRPH-546) ----------------------------------------------


def test_a_no_op_run_reports_nothing(db):
    """FOUND IN A PRODUCTION BOOT LOG. On an already-migrated deployment the report claimed
    `projects_pointed: 4, overrides: 2` while writing nothing at all.

    Both counts summed over the GROUPS `plan_migration` produced, and a group whose projects
    already have pointers writes nothing yet is still counted. That report sent the agent
    looking for an incident that did not exist.
    """
    _project(db, "p1", _blob(key="sk-live", model="claude-x"))
    _project(db, "p2", _blob(key="sk-live", model="claude-other"))
    mig.migrate(db)

    again = mig.migrate(db)

    assert again == {
        **again,
        "credentials_created": 0,
        "credentials_reused": 0,
        "projects_pointed": 0,
        "overrides": 0,
    }, f"a no-op run reported work: {again}"


def test_the_counts_match_what_actually_changed(db):
    """A first run reports exactly the rows it wrote — not the rows it looked at."""
    _project(db, "p1", _blob(key="sk-shared", model="claude-big"))
    _project(db, "p2", _blob(key="sk-shared", model="claude-cheap"))
    _project(db, "p3", _blob(key="sk-other", model="claude-big"))

    report = mig.migrate(db)

    assert report["credentials_created"] == 2
    assert report["projects_pointed"] == 3
    # Only p2 differs from its credential's chosen model.
    assert report["overrides"] == 1


def test_joining_an_existing_credential_is_reported_as_reuse(db):
    """A project that joins an existing credential is real work, and was previously invisible:
    `credentials_created` stayed 0 and nothing else said a pointer had been written."""
    _project(db, "p1", _blob("ollama", url="http://o:11434", key="", model="mistral"))
    mig.migrate(db)

    _project(db, "p2", _blob("ollama", url="http://o:11434", key="", model="qwen"))
    report = mig.migrate(db)

    assert report["credentials_created"] == 0
    assert report["credentials_reused"] == 1
    assert report["projects_pointed"] == 1
    assert report["overrides"] == 1


# ---- a removed rule stays removed -------------------------------------------------------------


def test_removing_an_override_rule_survives_the_next_migration(db):
    """THE BUG. Remove on the credentials page sets `credential_id` back to None — and the
    pointer was the migration's ONLY idempotency marker, so the next boot read "removed" as
    "never migrated" and re-pointed from the blob that is deliberately still on disk.

    Seen in the reference deployment's boot log: `projects_pointed: 2, overrides: 2` after a
    restart on a box nobody had configured. The rules the operator deleted resurrected."""
    _project(db, "p1", _blob("ollama", url="http://o:11434", key="", model="qwen"))
    mig.migrate(db)
    assert db.get(Project, "p1").credential_id is not None

    platform_svc.set_project_credential(db, "p1", credential_id=None, model_override="")
    assert db.get(Project, "p1").credential_id is None

    report = mig.migrate(db)  # the next boot

    assert db.get(Project, "p1").credential_id is None, (
        "the removed rule resurrected — the migration re-pointed a pointer the operator "
        "explicitly cleared"
    )
    assert db.get(Project, "p1").model_override == ""
    assert report["projects_pointed"] == 0
    assert report["overrides"] == 0


def test_set_then_remove_before_any_boot_stays_removed(db):
    """The window the setter must close on its own: a pointer set AND removed through the
    console with no boot in between. The migration's own marking never saw that pointer, so
    without the setter recording the operator's decision, the boot still migrates from the
    blob and resurrects a rule that existed only in the console."""
    _project(db, "p1", _blob("ollama", url="http://o:11434", key="", model="qwen"))
    db.add(Credential(id="cred_manual", org_id=None, kind="anthropic", label="manual",
                      api_key=secrets.encrypt("sk-live"), model="claude-x"))
    db.commit()

    platform_svc.set_project_credential(db, "p1", credential_id="cred_manual")
    platform_svc.set_project_credential(db, "p1", credential_id=None, model_override="")

    report = mig.migrate(db)  # the first boot AFTER the set-and-remove

    assert db.get(Project, "p1").credential_id is None, (
        "a rule removed in the console resurrected at the first boot afterwards"
    )
    assert report["projects_pointed"] == 0


def test_pointers_written_before_the_flag_are_protected_on_the_first_fixed_boot(db):
    """Upgrade path: the reference deployment's pointers were written before the flag
    existed. The first boot on the fixed cut must mark them, or the very next remove would
    still resurrect."""
    _project(db, "p1", _blob(key="sk-live"))
    mig.migrate(db)
    p = db.get(Project, "p1")
    p.credential_migrated = False  # the column did not exist when this pointer was written
    db.commit()

    mig.migrate(db)  # the first boot on the fixed cut

    platform_svc.set_project_credential(db, "p1", credential_id=None, model_override="")
    mig.migrate(db)  # the boot after the remove

    assert db.get(Project, "p1").credential_id is None, (
        "a pointer from before the flag resurrected after removal"
    )


def test_the_flag_does_not_stop_a_never_migrated_project(db):
    """Retry semantics must survive the flag: a project whose migration never succeeded —
    no pointer, no flag — still migrates. The flag only ever marks projects consumed once;
    a boot that cannot finish simply tries again next boot, as before."""
    _project(db, "p1", _blob(key="sk-one"))
    mig.migrate(db)
    assert db.get(Project, "p1").credential_migrated is True

    _project(db, "p2", _blob(key="sk-two"))
    report = mig.migrate(db)

    assert db.get(Project, "p2").credential_id is not None, (
        "the flag leaked: a never-migrated project was skipped"
    )
    assert report["credentials_created"] == 1
