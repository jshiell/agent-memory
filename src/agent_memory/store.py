import fcntl
import itertools
import os
import sqlite3
from contextlib import closing, contextmanager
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
    inode integer not null default 0,
    head_hash text not null default '',
    title text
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
    unique(file_id, uuid)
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
                _prepare(conn)
            except BaseException:
                conn.close()
                raise
    finally:
        os.umask(previous_umask)
    return conn


def _prepare(conn) -> None:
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


def back_up(path: Path, version: int) -> Path:
    """Copy the database beside itself, never replacing an earlier backup.

    Uses its own connection: a backup from a connection that is itself writing never finishes."""
    target = _free_backup_path(path, version)
    partial = path.with_name(path.name + ".bak.tmp")
    partial.unlink(missing_ok=True)
    partial.touch(mode=0o600)
    with closing(sqlite3.connect(path, timeout=30)) as source, closing(sqlite3.connect(partial)) as copy:
        source.backup(copy)
    partial.rename(target)
    return target


def _free_backup_path(path: Path, version: int) -> Path:
    first = path.with_name(f"{path.name}.v{version}.bak")
    numbered = (first.with_name(f"{first.name}.{n}") for n in itertools.count(2))
    return next(candidate for candidate in itertools.chain([first], numbered) if not candidate.exists())


@contextmanager
def _setup_lock(path: Path):
    """Serialise first-time setup across threads and processes."""
    with open(path.with_name(path.name + ".lock"), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def add_file(conn, path, project, session_id, is_sidechain=False) -> int:
    conn.execute(
        "insert or ignore into files(path, project, session_id, is_sidechain) values (?,?,?,?)",
        (str(path), project, session_id, int(is_sidechain)),
    )
    return conn.execute("select id from files where path = ?", (str(path),)).fetchone()[0]


def insert_event(conn, file_id, offset, event: Event) -> None:
    conn.execute(
        "insert into events(file_id, offset, uuid, parent_uuid, message_id, role, timestamp,"
        " cwd, git_branch, is_sidechain, is_meta, tool_name, is_tool_result, text)"
        " values (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            file_id, offset, event.uuid, event.parent_uuid, event.message_id, event.role,
            event.timestamp, event.cwd, event.git_branch, int(event.is_sidechain),
            int(event.is_meta), event.tool_name, int(bool(event.result_ids)), event.text,
        ),
    )


def set_title(conn, file_id, title: str) -> None:
    conn.execute("update files set title = ? where id = ?", (title, file_id))
