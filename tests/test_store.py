import sqlite3
import stat

import pytest

from agent_memory.parse import Event
from agent_memory.store import SCHEMA_VERSION, add_file, insert_event, open_db


def make_event(uuid="u1", text="hello world", **overrides):
    fields = dict(
        uuid=uuid,
        parent_uuid=None,
        message_id=None,
        role="user",
        timestamp="2026-12-12T00:00:00Z",
        cwd="/work",
        git_branch="main",
        is_sidechain=False,
        is_meta=False,
        tool_name=None,
        text=text,
    )
    fields.update(overrides)
    return Event(**fields)


@pytest.fixture
def db(tmp_path):
    return open_db(tmp_path / "data" / "index.db")


def test_inserted_event_is_found_by_fts_match(db):
    file_id = add_file(db, "/p/a.jsonl", project="p", session_id="s1")
    insert_event(db, file_id, 0, make_event(text="find_the_needle here"))

    rows = db.execute("select rowid from events_fts where events_fts match 'find_the_needle'").fetchall()

    assert len(rows) == 1


def test_underscore_identifier_matches_whole_token_only(db):
    file_id = add_file(db, "/p/a.jsonl", project="p", session_id="s1")
    insert_event(db, file_id, 0, make_event(text="find_the_needle"))

    assert db.execute("select count(*) from events_fts where events_fts match 'needle'").fetchone()[0] == 0


def test_directory_and_file_are_private(tmp_path):
    path = tmp_path / "data" / "index.db"

    open_db(path).close()

    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_wal_is_on_and_user_version_is_set(db):
    assert db.execute("pragma journal_mode").fetchone()[0] == "wal"
    assert db.execute("pragma user_version").fetchone()[0] == SCHEMA_VERSION


def test_same_uuid_in_same_file_is_rejected(db):
    file_id = add_file(db, "/p/a.jsonl", project="p", session_id="s1")
    insert_event(db, file_id, 0, make_event())

    with pytest.raises(sqlite3.IntegrityError):
        insert_event(db, file_id, 10, make_event())


def test_same_uuid_in_different_files_is_allowed(db):
    first = add_file(db, "/p/a.jsonl", project="p", session_id="s1")
    second = add_file(db, "/p/b.jsonl", project="p", session_id="s2")

    insert_event(db, first, 0, make_event())
    insert_event(db, second, 0, make_event())

    assert db.execute("select count(*) from events").fetchone()[0] == 2
