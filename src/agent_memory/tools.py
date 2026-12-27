"""The four memory tools. Each takes an open connection and returns plain data."""

import re
import sqlite3
import time
from pathlib import Path

TITLE_PROMPT_CHARS = 120
MAX_RESULTS = 200
MAX_PROJECT_SUGGESTIONS = 5
SNIPPET_TOKENS = 24
READ_ONLY_ACTIONS = (
    sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE,
)
PROGRESS_STEP = 1000  # SQLite VM instructions between time-budget checks


class NotInIndex(ValueError):
    """What was asked for is not indexed, or not indexed yet."""


def sessions_query(db_path, sql: str, max_rows: int = 200, max_cell_chars: int = 2000,
                   budget_seconds: float = 5.0) -> dict:
    """Run one read-only SQL statement on its own connection, bounded in time, rows and cell size."""
    conn = _open_read_only(db_path)
    try:
        deadline = time.monotonic() + budget_seconds
        conn.set_progress_handler(lambda: time.monotonic() > deadline, PROGRESS_STEP)
        cursor = conn.execute(sql)
        columns = [column[0] for column in cursor.description or []]
        fetched = cursor.fetchmany(max_rows + 1)
    except sqlite3.DatabaseError as error:
        raise ValueError(_query_error(error)) from error
    finally:
        conn.close()
    rows = fetched[:max_rows]
    return {
        "columns": columns,
        "rows": [[_cap_cell(cell, max_cell_chars) for cell in record] for record in rows],
        "truncated": len(fetched) > max_rows,
        "cells_truncated": any(
            isinstance(cell, str) and len(cell) > max_cell_chars for record in rows for cell in record
        ),
    }


def _open_read_only(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    conn.execute("pragma query_only=on")
    conn.set_authorizer(_authorize_read_only)
    return conn


def _authorize_read_only(action, arg1, *_) -> int:
    # FTS5 runs `pragma data_version` itself; every other pragma stays denied.
    allowed = action in READ_ONLY_ACTIONS or (action == sqlite3.SQLITE_PRAGMA and arg1 == "data_version")
    return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY


def _query_error(error: sqlite3.DatabaseError) -> str:
    message = str(error)
    if "one statement" in message:
        return "Give one statement at a time."
    if "interrupted" in message:
        return "Query exceeded its time budget and was stopped."
    if "not authorized" in message or "readonly" in message:
        return "Only read-only SELECT statements are allowed."
    return f"SQL error: {message}"


def _cap_cell(cell, max_chars: int):
    if isinstance(cell, bytes):
        return f"<binary, {len(cell)} bytes>"
    return cell[:max_chars] if isinstance(cell, str) else cell


def _check_result_count(name: str, value: int) -> None:
    if not 1 <= value <= MAX_RESULTS:
        raise ValueError(f"{name} must be between 1 and {MAX_RESULTS}, not {value}.")


def _check_project(conn, project: str | None) -> None:
    if project is None or conn.execute("select 1 from files where project = ? limit 1", (project,)).fetchone():
        return
    folder = re.split(r"[/\\]", project.rstrip("/\\"))[-1]
    similar = [name for name, in conn.execute(
        "select distinct project from files where instr(lower(project), lower(?)) order by project limit ?",
        (folder, MAX_PROJECT_SUGGESTIONS),
    )]
    hint = f"Did you mean: {', '.join(similar)}?" if similar else "sessions_list without a filter shows the names."
    raise NotInIndex(f"No project {project!r} in the index. {hint}")


def sessions_search(conn, query: str, project: str | None = None, limit: int = 20,
                    include_meta: bool = False) -> list[dict]:
    """Full-text search. Falls back to quoting each token when the query is not valid FTS syntax."""
    if not query.strip():
        raise ValueError("Empty search query: give at least one word to search for.")
    _check_result_count("limit", limit)
    _check_project(conn, project)
    try:
        return _search(conn, query, project, limit, include_meta)
    except sqlite3.OperationalError:
        pass
    quoted = " ".join(f'"{token}"' for token in re.findall(r"[^\s\"]+", query))
    try:
        return _search(conn, quoted, project, limit, include_meta)
    except sqlite3.OperationalError as error:
        raise ValueError(f"Unusable search query {query!r}: {error}") from error


def sessions_read(conn, session_id: str, around: str | None = None, count: int = 20,
                  max_chars: int = 2000) -> list[dict]:
    """A window of `count` events in time order: from the session start, or centred on event `around`.

    Events keep their order within a file even when timestamps are missing or out of order; time only
    merges the session's files. Events that vanished in a rewrite (offset < 0) count as a file of their own."""
    _check_result_count("count", count)
    if max_chars < 1:
        raise ValueError(f"max_chars must be at least 1, not {max_chars}.")
    rows = conn.execute(
        """
        select e.uuid, e.role, e.timestamp, e.is_sidechain, e.is_meta, e.text
        from events e join files f on f.id = e.file_id
        where f.session_id = ?
        window source as (partition by e.file_id, e.offset < 0)
        order by coalesce(max(e.timestamp) over (source order by e.offset), min(e.timestamp) over source),
                 f.is_sidechain, e.file_id, e.offset
        """,
        (session_id,),
    ).fetchall()
    if not rows:
        raise NotInIndex(f"No session {session_id!r} in the index.")
    start = _window_start(rows, around, count)
    return [
        {"event_uuid": uuid, "role": role, "timestamp": timestamp,
         "is_sidechain": bool(is_sidechain), "is_meta": bool(is_meta),
         "text": text[:max_chars], "truncated": len(text) > max_chars}
        for uuid, role, timestamp, is_sidechain, is_meta, text in rows[start:start + count]
    ]


def _window_start(rows, around: str | None, count: int) -> int:
    if around is None:
        return 0
    position = next((i for i, row in enumerate(rows) if row[0] == around), None)
    if position is None:
        raise NotInIndex(f"No event {around!r} in this session.")
    return max(0, min(position - count // 2, len(rows) - count))


def _search(conn, match: str, project, limit, include_meta) -> list[dict]:
    rows = conn.execute(
        """
        select f.source, f.project, f.session_id, e.uuid, e.role, e.timestamp,
               snippet(events_fts, 0, '[', ']', '…', :tokens)
        from events_fts
        join events e on e.id = events_fts.rowid
        join files f on f.id = e.file_id
        where events_fts match :match
          and (:project is null or f.project = :project)
          and (:include_meta or e.is_meta = 0)
        order by rank
        limit :limit
        """,
        {"match": match, "project": project, "limit": limit,
         "include_meta": int(include_meta), "tokens": SNIPPET_TOKENS},
    ).fetchall()
    return [
        {"source": source, "project": project_name, "session_id": session_id, "event_uuid": uuid,
         "role": role, "timestamp": timestamp, "snippet": snippet}
        for source, project_name, session_id, uuid, role, timestamp, snippet in rows
    ]


def sessions_list(conn, project: str | None = None, limit: int = 20) -> list[dict]:
    _check_result_count("limit", limit)
    _check_project(conn, project)
    rows = conn.execute(
        """
        select max(f.source), f.project, f.session_id,
               count(e.id), min(e.timestamp), max(e.timestamp),
               coalesce(max(case when f.is_sidechain = 0 then f.custom_title end),
                        max(case when f.is_sidechain = 0 then f.title end)),
               (select e2.text from events e2 join files f2 on f2.id = e2.file_id
                 where f2.project = f.project and f2.session_id = f.session_id
                   and e2.role = 'user' and e2.is_meta = 0 and e2.is_tool_result = 0
                 order by f2.is_sidechain, e2.offset < 0, e2.file_id, e2.offset limit 1)
        from files f left join events e on e.file_id = f.id
        where (:project is null or f.project = :project)
        group by f.project, f.session_id
        having count(e.id) > 0
        order by max(e.timestamp) desc, f.session_id
        limit :limit
        """,
        {"project": project, "limit": limit},
    ).fetchall()
    return [
        {
            "source": source,
            "project": project_name,
            "session_id": session_id,
            "event_count": count,
            "first_timestamp": first,
            "last_timestamp": last,
            "title": title or (prompt or "")[:TITLE_PROMPT_CHARS],
        }
        for source, project_name, session_id, count, first, last, title, prompt in rows
    ]
