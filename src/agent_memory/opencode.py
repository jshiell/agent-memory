"""Index sessions from OpenCode 2's own database, which is only ever read.

That database also holds credentials: name every column, and query only the session tables."""

import json
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_memory.ingest import BAD_LINE_ERRORS, IngestResult
from agent_memory.parse import Event, storable, tool_call_text, tool_input_json
from agent_memory.store import add_file, keep_skipped_line, store_differences

SOURCE = "opencode"
FIRST_STATE = 2  # added to OpenCode's sequence, which starts at -1, so 0 still means never read
PLACES_PER_MESSAGE = 2 ** 20
PLACES_PER_POSITION = 2  # a call and its output
META_TYPES = ("skill", "system", "synthetic")  # text given to the model that the user did not write
FINISHED = ("completed", "error")  # an unfinished call may be one to this server, not yet recognisable

OWN_TOOL_PREFIXES = ("agent-memory_", "agent-memory.")


@dataclass(frozen=True)
class Session:
    id: str
    path: str  # its row in `files`
    top_id: str  # the session the user started: this one, or for a subagent its topmost ancestor
    project: str  # of the topmost session
    cwd: str
    title: str | None
    state: int  # grows with every change to the session's content
    is_sidechain: bool


@dataclass(frozen=True)
class Message:
    id: str
    type: str
    created: int
    session: Session


@dataclass(frozen=True)
class SkippedRow:
    offsets: range  # where its events would have been
    error: str
    raw: bytes


class Transcript:
    """A session's events with their offsets, and the rows that could not be read."""

    def __init__(self):
        self.events: list[tuple[int, Event]] = []
        self.skipped: list[SkippedRow] = []

    def add(self, offsets: range, events: list[Event]) -> None:
        self.events += [(offset, event) for offset, event in zip(offsets, events) if event.text]

    @contextmanager
    def skipping_malformed(self, offsets: range, raw: str):
        try:
            yield
        except BAD_LINE_ERRORS as error:
            self.skipped.append(SkippedRow(offsets, f"{type(error).__name__}: {error}", raw.encode()))


class SourceUnreadable(Exception):
    """OpenCode's database could not be read. Its own type, because SQLite reports trouble with
    the index by the same errors, and that must stop the ingest."""


class Source:
    """OpenCode's database, opened read-only. Every read of it goes through `rows`."""

    def __init__(self, path: Path):
        self.path = path
        with _reading():
            self._conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=30)
        self._conn.text_factory = lambda raw: raw.decode(errors="replace")  # a bad byte must not fail the whole read

    def rows(self, sql: str, *parameters) -> list[tuple]:
        with _reading():
            return self._conn.execute(sql, parameters).fetchall()

    def has_table(self, name: str) -> bool:
        return bool(self.rows("select 1 from sqlite_master where type = 'table' and name = ?", name))

    @contextmanager
    def snapshot(self):
        """Everything read inside comes from one moment."""
        self.rows("begin")
        try:
            yield
        finally:
            self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


@contextmanager
def _reading():
    try:
        yield
    except sqlite3.DatabaseError as error:
        raise SourceUnreadable(str(error)) from error


def ingest_opencode(database, conn, budget_seconds: float | None = None) -> IngestResult:
    """Ingest the OpenCode sessions that changed since they were last read, newest first.
    The budget is checked between sessions, so every call makes progress and repeated calls converge."""
    deadline = None if budget_seconds is None else time.monotonic() + budget_seconds
    path = Path(database).resolve()
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return IngestResult(partial=False)
    except OSError:
        return IngestResult(partial=False, unreadable_files=1)
    try:
        source = Source(path)
        try:
            return IngestResult(partial=not _ingest_changed_sessions(source, conn, deadline))
        finally:
            source.close()
    except SourceUnreadable:
        conn.rollback()
        return IngestResult(partial=False, unreadable_files=1)


def _ingest_changed_sessions(source: Source, conn, deadline: float | None) -> bool:
    """True when it got through them all, False when time ran out first."""
    pending = [
        session_id for session_id in _session_ids(source) if _is_pending(conn, _read_session(source, conn, session_id))
    ]
    for done, session_id in enumerate(pending, start=1):
        _ingest_session(source, conn, session_id)
        out_of_time = deadline is not None and time.monotonic() >= deadline
        if out_of_time and done < len(pending):
            return False
    return True


def _session_ids(source: Source) -> list[str]:
    if not source.has_table("session_v2"):  # only OpenCode 1 has used this database
        return []
    return [session_id for session_id, in source.rows("select id from session_v2 order by time_updated desc, id")]


def _read_session(source: Source, conn, session_id: str) -> Session | None:
    """The session as it is now; None when OpenCode has deleted it."""
    found = source.rows(
        """
        select parent_id, directory, title, max(
            coalesce((select seq from event_sequence where aggregate_id = session_v2.id), -1),
            coalesce((select max(seq) from session_message where session_id = session_v2.id), -1)
        ) from session_v2 where id = ?
        """,
        session_id,
    )
    if not found:
        return None
    parent_id, directory, title, last_change = found[0]
    path = f"{source.path}#{session_id}"
    top_id, project = _topmost(source, conn, path, session_id, parent_id, directory)
    return Session(
        id=session_id, path=path, top_id=top_id, project=project,
        cwd=directory, title=title or None, state=last_change + FIRST_STATE, is_sidechain=parent_id is not None,
    )


def _topmost(source: Source, conn, path: str, session_id: str, parent_id: str | None, directory: str) -> tuple[str, str]:
    """The id and project of the session the user started, which a subagent's events belong to.
    OpenCode deletes a parent before its subagents. One already indexed then stays where it is."""
    seen = {session_id}
    while parent_id and parent_id not in seen:
        seen.add(parent_id)
        session_id = parent_id
        parent = source.rows("select parent_id, directory from session_v2 where id = ?", session_id)
        if not parent:
            stored = conn.execute("select session_id, project from files where path = ?", (path,)).fetchone()
            return stored or (session_id, _project_of(directory))
        parent_id, directory = parent[0]
    return session_id, _project_of(directory)


def _is_pending(conn, session: Session | None) -> bool:
    if session is None:
        return False
    stored = conn.execute(
        "select project, session_id, title, ingested_to from files where path = ?", (session.path,)
    ).fetchone()
    return stored != (session.project, session.top_id, session.title, session.state)


def _ingest_session(source: Source, conn, session_id: str) -> None:
    """Take the index's lock before reading, so a slow server cannot store older content over newer."""
    conn.execute("begin immediate")
    with source.snapshot():
        session = _read_session(source, conn, session_id)
        if _is_pending(conn, session):
            _store_session(conn, session, _read_transcript(source, session))
    conn.commit()


def _store_session(conn, session: Session, transcript: Transcript) -> None:
    file_id = add_file(conn, session.path, session.project, session.top_id, session.is_sidechain, SOURCE)
    store_differences(conn, file_id, transcript.events, unread=[row.offsets for row in transcript.skipped])
    for row in transcript.skipped:
        keep_skipped_line(conn, file_id, row.offsets.start, row.error, row.raw)
    conn.execute(
        "update files set project = ?, session_id = ?, title = ?, ingested_to = ? where id = ?",
        (session.project, session.top_id, session.title, session.state, file_id),
    )


def _read_transcript(source: Source, session: Session) -> Transcript:
    """The session's events. A later message never shifts an earlier one's offsets."""
    parts = _parts_by_message(source, session.id)
    transcript = Transcript()
    for message_id, message_type, seq, created, raw in source.rows(
        "select id, type, seq, time_created, data from session_message where session_id = ? order by seq", session.id
    ):
        message = Message(message_id, message_type, created, session)
        offsets = range(seq * PLACES_PER_MESSAGE, (seq + 1) * PLACES_PER_MESSAGE)
        if message_type == "assistant":
            _add_content(transcript, message, offsets, parts.get(message_id, []), raw)
        else:
            with transcript.skipping_malformed(offsets, raw):
                transcript.add(offsets, _events_of(message, json.loads(raw)))
    return transcript


def _add_content(transcript: Transcript, message: Message, offsets: range, parts: list[str], raw_message: str) -> None:
    """The parts stored outside the message, then those inside it."""
    inline = []
    with transcript.skipping_malformed(offsets[len(parts) * PLACES_PER_POSITION:], raw_message):
        inline = [json.dumps(part) for part in json.loads(raw_message).get("content", [])]
    for position, raw in enumerate(parts + inline):
        start = position * PLACES_PER_POSITION
        places = offsets[start:start + PLACES_PER_POSITION]
        with transcript.skipping_malformed(places, raw):
            transcript.add(places, _events_of_part(message, f"{message.id}:{position}", json.loads(raw)))


def _parts_by_message(source: Source, session_id: str) -> dict[str, list[str]]:
    """Assistant content stored outside its message; databases from before that change have no such table."""
    parts = {}
    if source.has_table("session_part"):
        for message_id, raw in source.rows(
            "select message_id, data from session_part where session_id = ? order by message_id, ordinal", session_id
        ):
            parts.setdefault(message_id, []).append(raw)
    return parts


def _project_of(directory: str) -> str:
    """The folder name Claude Code gives the same directory, so one filter finds both tools' sessions."""
    return re.sub("[^A-Za-z0-9]", "-", directory)


def _events_of(message: Message, data: dict) -> list[Event]:
    if message.type == "user":
        return [_event(message, message.id, "user", data["text"])]
    if message.type in META_TYPES:
        return [_event(message, message.id, "user", data["text"], is_meta=True)]
    if message.type == "compaction" and data["status"] == "completed":
        return [_event(message, message.id, "user", data["summary"], is_meta=True)]
    if message.type == "shell" and data["status"] != "running":
        return _shell_events(message, data)
    return []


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
    name, state, times = part["name"], part["state"], part["time"]
    call = _event(
        message, uuid, "assistant", tool_call_text(name, state["input"]), created=times["created"],
        tool_name=storable(name), tool_input=tool_input_json([(name, state["input"])]),
    )
    return [call, _result(message, uuid, _output_text(state), times)]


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


def _result(message: Message, call_uuid: str, text: str, times: dict) -> Event:
    return _event(
        message, f"{call_uuid}:result", "user", text, created=times.get("completed", times["created"]),
        result_ids=(call_uuid,),
    )


def _event(message: Message, uuid: str, role: str, text: str, created: int | None = None, **fields) -> Event:
    return Event(
        uuid=uuid, parent_uuid=None, message_id=message.id, role=role,
        timestamp=_timestamp(message.created if created is None else created), cwd=message.session.cwd,
        git_branch=None, is_sidechain=message.session.is_sidechain, text=storable(text),
        **{"is_meta": False, "tool_name": None, **fields},
    )


def _timestamp(epoch_ms: int) -> str:
    """The format Claude Code uses, because timestamps are compared as text."""
    try:
        moment = datetime.fromtimestamp(epoch_ms / 1000, UTC)
    except OSError as error:  # what some impossible times raise; it must count as malformed like the others
        raise ValueError(str(error)) from error
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{epoch_ms % 1000:03d}Z"
