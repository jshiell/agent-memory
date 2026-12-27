import fcntl
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from agent_memory.migrate import migrate
from agent_memory.parse import Event, storable

SCHEMA_VERSION = 3
VANISHED_SHIFT = 2 ** 62  # makes any offset negative and keeps the order

SCHEMA = """
create table files(
    id integer primary key,
    path text not null unique,
    project text not null,
    session_id text not null,
    is_sidechain integer not null default 0,
    ingested_to integer not null default 0,
    inode integer not null default 0,
    head_hash text not null default '',
    tail_hash text not null default '',
    title text,
    custom_title text,
    source text not null default 'claude-code'
);
create table events(
    id integer primary key,
    file_id integer not null references files(id),
    offset integer not null,
    uuid text not null,
    parent_uuid text,
    message_id text,
    role text not null,
    timestamp text,
    cwd text,
    git_branch text,
    is_sidechain integer not null,
    is_meta integer not null,
    tool_name text,
    is_tool_result integer not null default 0,
    text text not null,
    tool_input text,
    unique(file_id, uuid)
);
create table skipped_lines(
    file_id integer not null references files(id),
    offset integer not null,
    error text not null,
    raw blob not null,
    unique(file_id, offset, raw)
);
create table own_tool_calls(tool_use_id text primary key);
create index events_file_offset on events(file_id, offset);
create index events_uuid on events(uuid);
create virtual table events_fts using fts5(
    text, content='events', content_rowid='id',
    tokenize="unicode61 tokenchars '_'"
);
create trigger events_ai after insert on events begin
    insert into events_fts(rowid, text) values (new.id, new.text);
end;
create trigger events_ad after delete on events begin
    insert into events_fts(events_fts, rowid, text) values ('delete', old.id, old.text);
end;
"""


def open_db(path) -> sqlite3.Connection:
    path = Path(path)
    previous_umask = os.umask(0o077)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _setup_lock(path):
            conn = sqlite3.connect(path, timeout=30)
            try:
                _prepare(conn, path)
            except BaseException:
                conn.close()
                raise
    finally:
        os.umask(previous_umask)
    return conn


def _prepare(conn, path: Path) -> None:
    conn.execute("pragma journal_mode=wal")
    conn.execute("pragma busy_timeout=30000")
    version = conn.execute("pragma user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise ValueError(
            f"The index was written by a newer version of agent-memory (schema {version}, "
            f"this version knows {SCHEMA_VERSION}). Update agent-memory or restart the session."
        )
    if version == 0:
        conn.executescript(f"begin; {SCHEMA} pragma user_version={SCHEMA_VERSION}; commit;")
    elif version < SCHEMA_VERSION:
        migrate(conn, path, SCHEMA_VERSION)


@contextmanager
def _setup_lock(path: Path):
    """Serialise first-time setup across threads and processes."""
    with open(path.with_name(path.name + ".lock"), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def add_file(conn, path, project, session_id, is_sidechain=False, source="claude-code") -> int:
    conn.execute(
        "insert or ignore into files(path, project, session_id, is_sidechain, source) values (?,?,?,?,?)",
        (str(path), project, session_id, int(is_sidechain), source),
    )
    return conn.execute("select id from files where path = ?", (str(path),)).fetchone()[0]


def set_events_aside(conn, file_id, ingested_to: int) -> None:
    """Give a rewritten file's events negative offsets: kept and searchable, but no longer in the transcript."""
    conn.execute("update events set offset = offset - ? where file_id = ?", (ingested_to, file_id))


def insert_event(conn, file_id, offset, event: Event) -> None:
    """Store an event, replacing the copy set aside when its file was rewritten, if there is one."""
    conn.execute("delete from events where file_id = ? and uuid = ? and offset < 0", (file_id, event.uuid))
    conn.execute(
        "insert into events(file_id, offset, uuid, parent_uuid, message_id, role, timestamp,"
        " cwd, git_branch, is_sidechain, is_meta, tool_name, is_tool_result, text, tool_input)"
        " values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            file_id, offset, event.uuid, event.parent_uuid, event.message_id, event.role,
            event.timestamp, event.cwd, event.git_branch, int(event.is_sidechain),
            int(event.is_meta), event.tool_name, int(bool(event.result_ids)), event.text,
            event.tool_input,
        ),
    )


def store_differences(conn, file_id, events: list[tuple[int, Event]], unread: list[range]) -> None:
    """Store a transcript read whole, given with offsets, leaving events that are already stored as they are.
    Events no longer in it get negative offsets, once, as in `set_events_aside`,
    unless they are at offsets that could not be read this time."""
    stored = {
        uuid: columns for uuid, *columns in conn.execute(
            "select uuid, offset, role, timestamp, is_meta, tool_name, text, tool_input from events where file_id = ?",
            (file_id,),
        )
    }
    for offset, event in events:
        columns = [offset, event.role, event.timestamp, int(event.is_meta), event.tool_name, event.text, event.tool_input]
        if stored.get(event.uuid) != columns:
            conn.execute("delete from events where file_id = ? and uuid = ?", (file_id, event.uuid))
            insert_event(conn, file_id, offset, event)
    current = {event.uuid for _, event in events}
    vanished = [
        uuid for uuid, (offset, *_) in stored.items()
        if offset >= 0 and uuid not in current and not any(offset in offsets for offsets in unread)
    ]
    conn.executemany(
        "update events set offset = offset - ? where file_id = ? and uuid = ?",
        [(VANISHED_SHIFT, file_id, uuid) for uuid in vanished],
    )


def set_title(conn, file_id, title: str) -> None:
    conn.execute("update files set title = ? where id = ?", (title, file_id))


def set_custom_title(conn, file_id, title: str) -> None:
    conn.execute("update files set custom_title = ? where id = ?", (title, file_id))


def keep_skipped_line(conn, file_id, offset, error: str, raw: bytes) -> None:
    """Keep a line that could not be stored; its transcript may be deleted before a fix arrives."""
    conn.execute(
        "insert or ignore into skipped_lines(file_id, offset, error, raw) values (?,?,?,?)",
        (file_id, offset, storable(error), raw),
    )


def count_skipped_lines(conn) -> int:
    return conn.execute("select count(*) from skipped_lines").fetchone()[0]
