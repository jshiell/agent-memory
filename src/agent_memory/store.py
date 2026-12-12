import os
import sqlite3
from pathlib import Path

from agent_memory.parse import Event

SCHEMA_VERSION = 1

SCHEMA = """
create table files(
    id integer primary key,
    path text not null unique,
    project text not null,
    session_id text not null,
    is_sidechain integer not null default 0,
    offset integer not null default 0,
    size integer not null default 0,
    mtime_ns integer not null default 0,
    inode integer not null default 0,
    head_hash text not null default ''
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
    text text not null,
    unique(file_id, uuid)
);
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
        is_new = not path.exists()
        conn = sqlite3.connect(path, timeout=30)
    finally:
        os.umask(previous_umask)
    conn.execute("pragma journal_mode=wal")
    conn.execute("pragma busy_timeout=30000")
    if is_new or conn.execute("pragma user_version").fetchone()[0] == 0:
        conn.executescript(SCHEMA)
        conn.execute(f"pragma user_version={SCHEMA_VERSION}")
        conn.commit()
    return conn


def add_file(conn, path, project, session_id, is_sidechain=False) -> int:
    conn.execute(
        "insert or ignore into files(path, project, session_id, is_sidechain) values (?,?,?,?)",
        (str(path), project, session_id, int(is_sidechain)),
    )
    return conn.execute("select id from files where path = ?", (str(path),)).fetchone()[0]


def insert_event(conn, file_id, offset, event: Event) -> None:
    conn.execute(
        "insert into events(file_id, offset, uuid, parent_uuid, message_id, role, timestamp,"
        " cwd, git_branch, is_sidechain, is_meta, tool_name, text)"
        " values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            file_id, offset, event.uuid, event.parent_uuid, event.message_id, event.role,
            event.timestamp, event.cwd, event.git_branch, int(event.is_sidechain),
            int(event.is_meta), event.tool_name, event.text,
        ),
    )
