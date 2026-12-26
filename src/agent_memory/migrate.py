"""Upgrade a version 1 index in place. Most of its transcripts are gone, so it cannot be rebuilt."""

import json
import re
from pathlib import Path

from agent_memory.backup import back_up
from agent_memory.parse import storable, tool_call_text, tool_input_json

V1_TOOL_CALL = re.compile(r"(\S+) (\{.*\})")

# Renaming files.offset makes servers still running version 1 code fail before they write anything.
V2_TABLES = (
    "alter table files rename column offset to ingested_to",
    "alter table files add column tail_hash text not null default ''",
    "alter table files add column custom_title text",
    "alter table events add column tool_input text",
    """create table skipped_lines(
        file_id integer not null references files(id),
        offset integer not null,
        error text not null,
        raw blob not null,
        unique(file_id, offset, raw)
    )""",
)


def migrate_v1_to_v2(conn, path: Path) -> None:
    """The caller closes the connection on failure, which rolls everything back."""
    conn.execute("begin immediate")
    if conn.execute("pragma user_version").fetchone()[0] != 1:
        conn.rollback()
        return
    for statement in V2_TABLES:
        conn.execute(statement)
    _convert_tool_calls(conn)
    conn.execute("pragma user_version=2")
    # Other connections still see version 1 until the commit. Backing up last means a migration
    # that keeps failing does not leave a new backup on every attempt.
    back_up(path, version=1)
    conn.commit()


def _convert_tool_calls(conn) -> None:
    rows = conn.execute("select id, tool_name, text from events where tool_name is not null").fetchall()
    for event_id, tool_name, text in rows:
        try:
            converted = convert_tool_text(tool_name, text)
        except RecursionError:  # nested too deeply to walk
            converted = None
        if converted is not None:
            conn.execute("update events set text = ?, tool_input = ? where id = ?", (*converted, event_id))
    conn.execute("insert into events_fts(events_fts) values ('rebuild')")


def convert_tool_text(tool_name: str, text: str) -> tuple[str, str] | None:
    """New text and original input JSON for a version 1 tool-call row; None when it does not parse."""
    lines = []
    calls = []
    for line in text.split("\n"):
        call = _parse_v1_call(line)
        # tool_name is the row's first call, so anything before it is ordinary text.
        if call is None or (not calls and call[0] != tool_name):
            lines.append(line)
        else:
            calls.append(call)
            lines.append(tool_call_text(*call))
    if not calls:
        return None
    return storable("\n".join(lines)), tool_input_json(calls)


def _parse_v1_call(line: str) -> tuple[str, dict] | None:
    match = V1_TOOL_CALL.fullmatch(line)
    if match is None:
        return None
    try:
        tool_input = json.loads(match[2])
    except ValueError:
        return None
    # Version 1 wrote json.dumps output; JSON formatted any other way is text that merely looks similar.
    return (match[1], tool_input) if json.dumps(tool_input) == match[2] else None
