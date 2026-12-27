"""Builder for a fake OpenCode 2 database: the four tables agent-memory reads, plus one it must not."""

import json
import sqlite3
from contextlib import contextmanager

START = 1_798_000_000_000  # 2026-12-23T04:26:40.000Z, in OpenCode's epoch milliseconds

TABLES = """
create table session_v2(
    id text primary key, parent_id text, directory text not null, title text,
    time_created integer not null, time_updated integer not null, revert text
);
create table session_message(
    id text primary key, session_id text not null, type text not null, seq integer not null,
    time_created integer not null, time_updated integer not null, data text not null,
    unique(session_id, seq)
);
create table session_part(
    message_id text not null, session_id text not null, ordinal integer not null, type text not null,
    call_id text, time_created integer not null, time_updated integer not null, data text not null,
    primary key(message_id, ordinal)
);
create table event_sequence(aggregate_id text primary key, seq integer not null, owner_id text);
create table credential(id text primary key, value text);
insert into credential values ('c1', 'secrettoken');
"""


class FakeOpenCode:
    """Every change advances the session's sequence in the same transaction, as OpenCode's own events do."""

    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.execute("pragma journal_mode=wal")
        self.conn.executescript(TABLES)

    @contextmanager
    def change(self, session_id):
        """One transaction; gives the new sequence."""
        self.conn.execute("begin immediate")
        self.conn.execute("update event_sequence set seq = seq + 1 where aggregate_id = ?", (session_id,))
        yield self.conn.execute(
            "select coalesce(max(seq), 0) from event_sequence where aggregate_id = ?", (session_id,)
        ).fetchone()[0]
        self.conn.execute("commit")

    def session(self, session_id="ses_1", directory="/work/a", title="A title", parent=None, updated=START):
        self.conn.execute(
            "insert into session_v2 values (?,?,?,?,?,?,null)",
            (session_id, parent, directory, title, START, updated),
        )
        self.conn.execute("insert into event_sequence values (?, 0, null)", (session_id,))

    def message(self, message_id, message_type, data, session_id="ses_1", seq=None):
        """Add a message one second after the previous one. Give `seq` when the session has no sequence row."""
        with self.change(session_id) as next_seq:
            seq = next_seq if seq is None else seq
            time = START + seq * 1000
            self.conn.execute(
                "insert into session_message values (?,?,?,?,?,?,?)",
                (message_id, session_id, message_type, seq, time, time, json.dumps(data)),
            )

    def user(self, message_id, text, session_id="ses_1"):
        self.message(message_id, "user", {"text": text}, session_id)

    def assistant(self, message_id, *content, session_id="ses_1"):
        self.message(message_id, "assistant", {"content": list(content)}, session_id)

    def edit_silently(self, message_id, data):
        """Change a message without advancing the sequence, which OpenCode never does."""
        self.conn.execute("update session_message set data = ? where id = ?", (json.dumps(data), message_id))

    def edit(self, message_id, data, session_id="ses_1"):
        with self.change(session_id):
            self.edit_silently(message_id, data)

    def remove(self, *message_ids, session_id="ses_1"):
        """What a committed revert does."""
        with self.change(session_id):
            self.conn.executemany("delete from session_part where message_id = ?", [(i,) for i in message_ids])
            self.conn.executemany("delete from session_message where id = ?", [(i,) for i in message_ids])

    def part(self, message_id, ordinal, data, session_id="ses_1"):
        with self.change(session_id) as seq:
            time = START + seq * 1000
            self.conn.execute(
                "insert or replace into session_part values (?,?,?,?,?,?,?,?)",
                (message_id, session_id, ordinal, data["type"], data.get("id"), time, time, json.dumps(data)),
            )


def text(value):
    return {"type": "text", "text": value}


def reasoning(value):
    return {"type": "reasoning", "text": value}


def tool(name, tool_input, *content, status="completed", **state):
    """A tool call made 100 ms after START and finished 250 ms after it."""
    return {
        "type": "tool", "id": "call_1", "name": name,
        "state": {"status": status, "input": tool_input, "content": list(content), **state},
        "time": {"created": START + 100, "completed": START + 250},
    }
