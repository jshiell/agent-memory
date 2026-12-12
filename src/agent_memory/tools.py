"""The four memory tools. Each takes an open connection and returns plain data."""

import re
import sqlite3

TITLE_PROMPT_CHARS = 120
SNIPPET_TOKENS = 24


def sessions_search(conn, query: str, project: str | None = None, limit: int = 20,
                    include_meta: bool = False) -> list[dict]:
    """Full-text search. Falls back to quoting each token when the query is not valid FTS syntax."""
    if not query.strip():
        raise ValueError("Empty search query: give at least one word to search for.")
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
    """A window of `count` events in time order: from the session start, or centred on event `around`."""
    rows = conn.execute(
        """
        select e.uuid, e.role, e.timestamp, e.is_sidechain, e.is_meta, e.text
        from events e join files f on f.id = e.file_id
        where f.session_id = ?
        order by e.timestamp, e.file_id, e.offset
        """,
        (session_id,),
    ).fetchall()
    if not rows:
        raise ValueError(f"No session {session_id!r} in the index.")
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
        raise ValueError(f"No event {around!r} in this session.")
    return max(0, min(position - count // 2, len(rows) - count))


def _search(conn, match: str, project, limit, include_meta) -> list[dict]:
    rows = conn.execute(
        """
        select f.project, f.session_id, e.uuid, e.role, e.timestamp,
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
        {"project": project_name, "session_id": session_id, "event_uuid": uuid,
         "role": role, "timestamp": timestamp, "snippet": snippet}
        for project_name, session_id, uuid, role, timestamp, snippet in rows
    ]


def sessions_list(conn, project: str | None = None, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        """
        select f.project, f.session_id,
               count(e.id), min(e.timestamp), max(e.timestamp),
               max(case when f.is_sidechain = 0 then f.title end),
               (select e2.text from events e2 join files f2 on f2.id = e2.file_id
                 where f2.project = f.project and f2.session_id = f.session_id
                   and e2.role = 'user' and e2.is_meta = 0 and e2.is_tool_result = 0
                 order by e2.timestamp, e2.file_id, e2.offset limit 1)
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
            "project": project_name,
            "session_id": session_id,
            "event_count": count,
            "first_timestamp": first,
            "last_timestamp": last,
            "title": title or (prompt or "")[:TITLE_PROMPT_CHARS],
        }
        for project_name, session_id, count, first, last, title, prompt in rows
    ]
