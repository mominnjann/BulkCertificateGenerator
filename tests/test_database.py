import pytest

from database import Database


def test_description_persists_across_instances(tmp_path):
    path = tmp_path / "p.db"
    Database(path).set_description("First description.")
    assert Database(path).get_description() == "First description."   # simulated bot restart


def test_new_description_replaces_old(db):
    db.set_description("one")
    db.set_description("two  with  spaces & punctuation!")
    assert db.get_description() == "two  with  spaces & punctuation!"


def test_no_description_initially(db):
    assert db.get_description() is None


def test_empty_description_rejected(db):
    with pytest.raises(ValueError):
        db.set_description("   ")


def test_admin_sync(db):
    db.sync_admins([1, 2])
    assert db.is_admin(1) and db.is_admin(2) and not db.is_admin(3) and not db.is_admin(None)
    db.sync_admins([2])
    assert not db.is_admin(1)


def test_history(db):
    db.add_history(111, "batch", "EDS", 3, 3, 0)
    assert db.recent_history()[0]["event"] == "EDS"
