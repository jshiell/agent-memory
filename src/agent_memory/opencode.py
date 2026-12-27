"""Index sessions from OpenCode 2's own database, which is only ever read.

That database also holds credentials: name every column, and query only the session tables."""

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_memory.ingest import IngestResult
from agent_memory.parse import Event, storable, tool_call_text, tool_input_json
from agent_memory.store import add_file, insert_event, set_title

SOURCE = "opencode"
PLACES_PER_MESSAGE = 2 ** 20
PLACES_PER_POSITION = 2  # a call and its output
META_TYPES = ("skill", "system", "synthetic")  # text given to the model that the user did not write
FINISHED = ("completed", "error")  # an unfinished call may be one to this server, not yet recognisable

OWN_TOOL_PREFIXES = ("agent-memory_", "agent-memory.")


@dataclass(frozen=True)
class Message:
    id: str
    type: str
    created: int
    cwd: str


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
        for place, event in _events_of(Message(message_id, message_type, created, directory), data):
            insert_event(conn, file_id, seq * PLACES_PER_MESSAGE + place, event)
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


def _events_of(message: Message, data: dict) -> list[tuple[int, Event]]:
    """The events of one message, each with its place: two places per position, for a call and its output."""
    if message.type == "user":
        events = [(0, _event(message, message.id, "user", data["text"]))]
    elif message.type in META_TYPES:
        events = [(0, _event(message, message.id, "user", data["text"], is_meta=True))]
    elif message.type == "compaction" and data["status"] == "completed":
        events = [(0, _event(message, message.id, "user", data["summary"], is_meta=True))]
    elif message.type == "shell" and data["status"] != "running":
        events = list(enumerate(_shell_events(message, data)))
    elif message.type == "assistant":
        events = [
            (position * PLACES_PER_POSITION + place, event)
            for position, part in enumerate(data["content"])
            for place, event in enumerate(_events_of_part(message, f"{message.id}:{position}", part))
        ]
    else:
        events = []
    return [(place, event) for place, event in events if event.text]


def _events_of_part(message: Message, uuid: str, part: dict) -> list[Event]:
    if part["type"] == "text":
        return [_event(message, uuid, "assistant", part["text"])]
    if part["type"] == "tool" and part["state"]["status"] in FINISHED and not _is_own_call(part):
        return _tool_events(message, uuid, part)
    return []


def _is_own_call(part: dict) -> bool:
    """Skip this server's own tool calls, so searching never re-indexes its own hits.
    OpenCode usually makes them from a script, whose own record lists the tools it called."""
    if part["name"] == "execute":
        calls = part["state"].get("metadata", {}).get("toolCalls", [])
        return any(call["tool"].startswith(OWN_TOOL_PREFIXES) for call in calls)
    return part["name"].startswith(OWN_TOOL_PREFIXES)


def _tool_events(message: Message, uuid: str, part: dict) -> list[Event]:
    name, state, time = part["name"], part["state"], part["time"]
    call = _event(
        message, uuid, "assistant", tool_call_text(name, state["input"]), created=time["created"],
        tool_name=name, tool_input=tool_input_json([(name, state["input"])]),
    )
    return [call, _result(message, uuid, _output_text(state), time)]


def _shell_events(message: Message, data: dict) -> list[Event]:
    """A command the user ran, so it is the user's text; `output` is absent when nothing was captured."""
    command = _event(message, message.id, "user", data["command"], created=data["time"]["created"])
    return [command, _result(message, message.id, data.get("output", {}).get("output", ""), data["time"])]


def _output_text(state: dict) -> str:
    """Only the text: files can be inline base64."""
    texts = [item["text"] for item in state.get("content", []) if item["type"] == "text"]
    if state["status"] == "error":
        texts.append(state["error"]["message"])
    return "\n".join(texts)


def _result(message: Message, call_uuid: str, text: str, time: dict) -> Event:
    return _event(
        message, f"{call_uuid}:result", "user", text, created=time.get("completed", time["created"]),
        result_ids=(call_uuid,),
    )


def _event(message: Message, uuid: str, role: str, text: str, created: int | None = None, **fields) -> Event:
    return Event(
        uuid=uuid, parent_uuid=None, message_id=message.id, role=role,
        timestamp=_timestamp(message.created if created is None else created), cwd=message.cwd,
        git_branch=None, is_sidechain=False, text=storable(text), **{"is_meta": False, "tool_name": None, **fields},
    )


def _timestamp(epoch_ms: int) -> str:
    """The format Claude Code uses, because timestamps are compared as text."""
    return datetime.fromtimestamp(epoch_ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{epoch_ms % 1000:03d}Z"
