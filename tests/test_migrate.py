import json
import sqlite3
import threading
from pathlib import Path

import pytest

from agent_memory import migrate
from agent_memory.store import SCHEMA_VERSION, open_db

SCHEMA_V1 = Path(__file__).with_name("schema_v1.sql").read_text()
SCHEMA_V2 = Path(__file__).with_name("schema_v2.sql").read_text()
ESCAPED = r'Write {"content": "alpha\nbravo caf\u00e9"}'


@pytest.fixture
def v1_path(tmp_path):
    return tmp_path / "index.db"


def create_v1(path, *events):
    """A version 1 database holding (uuid, tool_name, text) events in one file."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V1)
    conn.execute("insert into files(id, path, project, session_id, offset, title) values (1, '/p/a', 'p', 's1', 99, 'T')")
    conn.executemany(
        "insert into events(file_id, offset, uuid, role, is_sidechain, is_meta, tool_name, text)"
        " values (1, ?, ?, 'assistant', 0, 0, ?, ?)",
        [(offset, *event) for offset, event in enumerate(events)],
    )
    conn.commit()
    conn.close()


def create_v2(path):
    """A version 2 database with one file and one event that looks like a version 1 tool call."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V2)
    conn.execute("insert into files(id, path, project, session_id, ingested_to, title) values (1, '/p/a', 'p', 's1', 99, 'T')")
    conn.execute(
        "insert into events(file_id, offset, uuid, role, is_sidechain, is_meta, tool_name, text, tool_input)"
        " values (1, 0, 'a1', 'assistant', 0, 0, 'Write', ?, '[]')",
        (ESCAPED,),
    )
    conn.commit()
    conn.close()


def hits(conn, word):
    return conn.execute("select count(*) from events_fts where events_fts match ?", (word,)).fetchone()[0]


def text_of(conn, uuid):
    return conn.execute("select text from events where uuid = ?", (uuid,)).fetchone()[0]


def columns(conn):
    return {
        table: {column[1] for column in conn.execute(f"pragma table_info({table})")}
        for table in ("files", "events", "own_tool_calls", "skipped_lines")
    }


def test_stored_tool_calls_become_searchable(v1_path):
    create_v1(v1_path, ("a1", "Write", ESCAPED), ("a2", None, ESCAPED))

    conn = open_db(v1_path)

    assert text_of(conn, "a1") == "Write\ncontent: alpha\nbravo café"
    assert json.loads(conn.execute("select tool_input from events where uuid = 'a1'").fetchone()[0]) == [
        {"name": "Write", "input": {"content": "alpha\nbravo café"}}
    ]
    assert hits(conn, "bravo") == 1
    assert hits(conn, "nbravo") == 1, "only the non-tool row, which must stay unchanged"
    assert text_of(conn, "a2") == ESCAPED
    conn.execute("insert into events_fts(events_fts, rank) values ('integrity-check', 1)")


def test_text_beside_tool_calls_is_kept(v1_path):
    create_v1(v1_path, ("a1", "Bash", 'see config {"a": 1}\nBash {"command": "ls"}\nRead {"path": "x"}'))

    assert text_of(open_db(v1_path), "a1") == 'see config {"a": 1}\nBash\ncommand: ls\nRead\npath: x'


@pytest.mark.parametrize("text", ["Bash null", 'Bash {"command": ', "Bash", ""])
def test_row_that_does_not_parse_is_left_unchanged(v1_path, text):
    create_v1(v1_path, ("a1", "Bash", text), ("a2", "Write", ESCAPED))

    conn = open_db(v1_path)

    assert conn.execute("select text, tool_input from events where uuid = 'a1'").fetchone() == (text, None)
    assert hits(conn, "bravo") == 1


def test_escaped_lone_surrogate_does_not_stop_the_migration(v1_path):
    create_v1(v1_path, ("a1", "Bash", r'Bash {"command": "before \ud83d after"}'))

    assert text_of(open_db(v1_path), "a1") == "Bash\ncommand: before \ufffd after"


def test_migrated_schema_matches_a_new_database(v1_path, tmp_path):
    create_v1(v1_path)

    migrated = open_db(v1_path)

    assert migrated.execute("pragma user_version").fetchone()[0] == SCHEMA_VERSION
    assert columns(migrated) == columns(open_db(tmp_path / "new" / "index.db"))
    assert migrated.execute("select ingested_to, title, tail_hash, custom_title from files").fetchall() == [
        (99, "T", "", None)
    ]


def test_code_from_version_1_cannot_ingest_into_a_migrated_database(v1_path):
    create_v1(v1_path)

    with pytest.raises(sqlite3.OperationalError, match="no such column: offset"):
        open_db(v1_path).execute("select offset, inode, head_hash from files where id = 1")


def test_version_1_is_backed_up_first(v1_path):
    create_v1(v1_path, ("a1", "Write", ESCAPED))

    open_db(v1_path)

    backup = sqlite3.connect(v1_path.with_name("index.db.v1.bak"))
    assert backup.execute("pragma user_version").fetchone()[0] == 1
    assert text_of(backup, "a1") == ESCAPED


@pytest.mark.parametrize("broken_step", ["convert_tool_text", "back_up"])
def test_failed_migration_leaves_version_1_intact_without_piling_up_backups(v1_path, monkeypatch, broken_step):
    create_v1(v1_path, ("a1", "Write", ESCAPED))

    def fail(*args, **kwargs):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(migrate, broken_step, fail)
        with pytest.raises(RuntimeError):
            open_db(v1_path)

    raw = sqlite3.connect(v1_path)
    assert raw.execute("pragma user_version").fetchone()[0] == 1
    assert raw.execute("select offset from files").fetchone() == (99,)
    assert text_of(raw, "a1") == ESCAPED
    raw.close()
    assert list(v1_path.parent.glob("*.bak*")) == []
    assert hits(open_db(v1_path), "bravo") == 1


def open_concurrently(path):
    """Open the database from several threads at once; the errors they raised."""
    errors = []

    def worker():
        try:
            open_db(path).close()
        except Exception as error:  # noqa: BLE001 - collected for the assertion
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return errors


def test_concurrent_opens_migrate_once(v1_path):
    create_v1(v1_path, ("a1", "Write", ESCAPED))

    assert open_concurrently(v1_path) == []

    assert [path.name for path in v1_path.parent.glob("*.bak*")] == ["index.db.v1.bak"]
    assert text_of(open_db(v1_path), "a1") == "Write\ncontent: alpha\nbravo café"


def test_very_deeply_nested_input_is_left_unchanged(v1_path):
    nested = 'Bash {"a": ' + "[" * 1100 + "]" * 1100 + "}"
    create_v1(v1_path, ("a1", "Bash", nested), ("a2", "Write", ESCAPED))

    conn = open_db(v1_path)

    assert text_of(conn, "a1") == nested
    assert hits(conn, "bravo") == 1


def test_text_that_only_resembles_a_stored_tool_call_is_kept(v1_path):
    create_v1(v1_path, ("a1", "Bash", 'Bash {"command": "ls"}\nconfig {"a":   1}'))

    conn = open_db(v1_path)

    assert text_of(conn, "a1") == 'Bash\ncommand: ls\nconfig {"a":   1}'
    assert len(json.loads(conn.execute("select tool_input from events").fetchone()[0])) == 1


def test_version_2_gains_a_source_and_keeps_its_rows(v1_path, tmp_path):
    create_v2(v1_path)

    migrated = open_db(v1_path)

    assert migrated.execute("pragma user_version").fetchone()[0] == SCHEMA_VERSION
    assert columns(migrated) == columns(open_db(tmp_path / "new" / "index.db"))
    assert migrated.execute("select id, ingested_to, title, source from files").fetchall() == [(1, 99, "T", "claude-code")]
    assert migrated.execute("select text, tool_input from events").fetchall() == [(ESCAPED, "[]")]
    backup = sqlite3.connect(v1_path.with_name("index.db.v2.bak"))
    assert backup.execute("pragma user_version").fetchone()[0] == 2
    assert text_of(backup, "a1") == ESCAPED


def test_failed_migration_leaves_version_2_intact(v1_path, monkeypatch):
    create_v2(v1_path)

    def fail(*args, **kwargs):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "back_up", fail)
        with pytest.raises(RuntimeError):
            open_db(v1_path)

    raw = sqlite3.connect(v1_path)
    assert raw.execute("pragma user_version").fetchone()[0] == 2
    assert "source" not in columns(raw)["files"]
    raw.close()
    assert list(v1_path.parent.glob("*.bak*")) == []


def test_concurrent_opens_migrate_version_2_once(v1_path):
    create_v2(v1_path)

    assert open_concurrently(v1_path) == []

    assert [path.name for path in v1_path.parent.glob("*.bak*")] == ["index.db.v2.bak"]
    assert text_of(open_db(v1_path), "a1") == ESCAPED
