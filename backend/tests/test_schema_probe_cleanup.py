"""GRPH-3780: a probe directory the run made is removed; one it was handed is kept."""
import os

from tests import schema_probe


def test_owned_directory_is_removed(monkeypatch):
    monkeypatch.delenv(schema_probe.ENV_DIR, raising=False)
    owned = schema_probe.claim_dir()
    try:
        assert owned and os.path.isdir(owned)
        assert os.environ[schema_probe.ENV_DIR] == owned
        open(os.path.join(owned, "1.json"), "w").write("{}")
        schema_probe.release_dir(owned)
        assert not os.path.exists(owned)
        assert schema_probe.ENV_DIR not in os.environ
    finally:
        schema_probe.release_dir(owned)


def test_supplied_directory_is_never_removed(monkeypatch, tmp_path):
    monkeypatch.setenv(schema_probe.ENV_DIR, str(tmp_path))
    (tmp_path / "1.json").write_text("{}")
    owned = schema_probe.claim_dir()
    assert owned is None
    schema_probe.release_dir(owned)
    assert (tmp_path / "1.json").exists()
    assert os.environ[schema_probe.ENV_DIR] == str(tmp_path)
