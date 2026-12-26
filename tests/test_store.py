import sqlite3
import stat
import threading

import pytest

from agent_memory import store
from agent_memory.backup import back_up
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


def test_interrupted_schema_creation_leaves_a_database_that_opens_next_time(tmp_path, monkeypatch):
    path = tmp_path / "index.db"
    with monkeypatch.context() as patch:
        patch.setattr(store, "SCHEMA", store.SCHEMA + "create table broken(")
        with pytest.raises(sqlite3.Error):
            open_db(path)

    assert open_db(path).execute("select count(*) from events").fetchone() == (0,)


def test_database_from_a_newer_version_is_refused_and_its_connection_closed(tmp_path, monkeypatch):
    path = tmp_path / "index.db"
    conn = open_db(path)
    conn.execute(f"pragma user_version={SCHEMA_VERSION + 1}")
    conn.close()
    opened = []
    real_connect = sqlite3.connect

    def recording_connect(*args, **kwargs):
        opened.append(real_connect(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(sqlite3, "connect", recording_connect)

    with pytest.raises(ValueError, match="newer version of agent-memory"):
        open_db(path)

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("select 1")


def test_backup_is_private_and_holds_the_same_data(tmp_path):
    path = tmp_path / "index.db"
    conn = open_db(path)
    insert_event(conn, add_file(conn, "/p/a.jsonl", project="p", session_id="s1"), 0, make_event())
    conn.commit()

    backup = back_up(path, version=1)

    assert backup == tmp_path / "index.db.v1.bak"
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert sqlite3.connect(backup).execute("select uuid from events").fetchall() == [("u1",)]


def test_backup_never_overwrites_an_earlier_one(tmp_path):
    path = tmp_path / "index.db"
    open_db(path).close()
    (tmp_path / "index.db.v1.bak").write_text("precious")

    assert back_up(path, version=1) == tmp_path / "index.db.v1.bak.2"
    assert back_up(path, version=1) == tmp_path / "index.db.v1.bak.3"
    assert (tmp_path / "index.db.v1.bak").read_text() == "precious"


def test_backup_completes_while_another_connection_holds_the_write_lock(tmp_path):
    path = tmp_path / "index.db"
    writer = open_db(path)
    writer.execute("begin immediate")
    backups = []

    thread = threading.Thread(target=lambda: backups.append(back_up(path, version=1)), daemon=True)
    thread.start()
    thread.join(timeout=10)

    assert backups == [tmp_path / "index.db.v1.bak"]
