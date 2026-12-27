"""Index sessions from OpenCode 2's own database, which is only ever read.

That database also holds credentials: name every column, and query only the session tables."""

import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from agent_memory.ingest import IngestResult
from agent_memory.parse import Event, storable
from agent_memory.store import add_file, insert_event, set_title

SOURCE = "opencode"
OFFSETS_PER_MESSAGE = 2 ** 20
OFFSETS_PER_POSITION = 2  # a call and its output


def ingest_opencode(database, conn, budget_seconds: float | None = None) -> IngestResult:
    """Ingest OpenCode sessions."""
    database = Path(database).resolve()
    source = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        for session in source.execute("select id, directory, title from session_v2").fetchall():
            _ingest_session(source, conn, database, *session)
    finally:
        source.close()
    return IngestResult(partial=False)


def _ingest_session(source, conn, database, session_id, directory, title) -> None:
    conn.execute("begin immediate")
    file_id = add_file(conn, f"{database}#{session_id}", _project_of(directory), session_id, source=SOURCE)
    if title:
        set_title(conn, file_id, storable(title))
    parts = _parts_by_message(source, session_id)
    for message_id, message_type, seq, created, raw in source.execute(
        "select id, type, seq, time_created, data from session_message where session_id = ? order by seq",
        (session_id,),
    ):
        data = json.loads(raw)
        if message_type == "assistant":
            data["content"] = parts.get(message_id, []) + data.get("content", [])
        for position, event in _events_of(message_id, message_type, created, data, directory):
            offset = seq * OFFSETS_PER_MESSAGE + position * OFFSETS_PER_POSITION
            insert_event(conn, file_id, offset, event)
    conn.commit()


def _parts_by_message(source, session_id) -> dict[str, list[dict]]:
    """Assistant content stored outside its message; databases from before that change have no such table."""
    if not _has_table(source, "session_part"):
        return {}
    parts = {}
    for message_id, raw in source.execute(
        "select message_id, data from session_part where session_id = ? order by message_id, ordinal", (session_id,)
    ):
        parts.setdefault(message_id, []).append(json.loads(raw))
    return parts


def _has_table(source, name: str) -> bool:
    return source.execute("select 1 from sqlite_master where type = 'table' and name = ?", (name,)).fetchone() is not None


def _project_of(directory: str) -> str:
    """The folder name Claude Code gives the same directory, so one filter finds both tools' sessions."""
    return re.sub("[^A-Za-z0-9]", "-", directory)


def _events_of(message_id, message_type, created, data, cwd):
    """The events of one message, each with its position in the message."""
    if message_type == "user" and data["text"]:
        yield 0, _event(message_id, message_id, "user", created, cwd, data["text"])
    if message_type == "assistant":
        for position, part in enumerate(data["content"]):
            if part["type"] == "text" and part["text"]:
                yield position, _event(f"{message_id}:{position}", message_id, "assistant", created, cwd, part["text"])


def _event(uuid, message_id, role, created, cwd, text) -> Event:
    return Event(
        uuid=uuid, parent_uuid=None, message_id=message_id, role=role, timestamp=_timestamp(created),
        cwd=cwd, git_branch=None, is_sidechain=False, is_meta=False, tool_name=None, text=storable(text),
    )


def _timestamp(epoch_ms: int) -> str:
    """The format Claude Code uses, because timestamps are compared as text."""
    return datetime.fromtimestamp(epoch_ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{epoch_ms % 1000:03d}Z"
