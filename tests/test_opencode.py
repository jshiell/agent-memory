import json
import shutil
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_memory.ingest import IngestResult
from agent_memory.opencode import ingest_opencode
from agent_memory.store import open_db
from agent_memory.tools import sessions_list, sessions_read, sessions_search
from opencode_db import START, FakeOpenCode, reasoning, text, tool


@pytest.fixture
def opencode(tmp_path):
    return FakeOpenCode(tmp_path / "opencode" / "opencode.db")


def stored_texts(db):
    return [text for text, in db.execute("select text from events order by file_id, offset")]


def test_user_and_assistant_text_is_indexed_as_a_session(opencode, db):
    opencode.session("ses_1", directory="/work/my.app", title="Configure nginx")
    opencode.user("msg_1", "how do I configure nginx")
    opencode.assistant("msg_2", reasoning("let me think"), text("first part"), text(""), text("second part"))

    ingest_opencode(opencode.path, db)

    assert sessions_list(db) == [{
        "source": "opencode", "project": "-work-my-app", "session_id": "ses_1", "event_count": 3,
        "first_timestamp": "2026-12-23T04:26:41.000Z", "last_timestamp": "2026-12-23T04:26:42.000Z",
        "title": "Configure nginx",
    }]
    assert [(e["event_uuid"], e["role"], e["timestamp"], e["text"]) for e in sessions_read(db, "ses_1")] == [
        ("msg_1", "user", "2026-12-23T04:26:41.000Z", "how do I configure nginx"),
        ("msg_2:1", "assistant", "2026-12-23T04:26:42.000Z", "first part"),
        ("msg_2:3", "assistant", "2026-12-23T04:26:42.000Z", "second part"),
    ]


def test_separately_stored_parts_come_before_content_still_in_the_message(opencode, db):
    opencode.session()
    opencode.assistant("msg_1", text("still inline"))
    opencode.part("msg_1", 1, text("part one"))
    opencode.part("msg_1", 0, text("part zero"))
    opencode.assistant("msg_2", text("next message"))

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["part zero", "part one", "still inline", "next message"]


def test_a_database_from_before_the_part_table_is_indexed(opencode, db):
    opencode.conn.execute("drop table session_part")
    opencode.session()
    opencode.assistant("msg_1", text("inline"))

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["inline"]


def test_a_finished_tool_call_is_stored_as_a_call_and_its_result(opencode, db):
    opencode.session()
    image = {"type": "file", "uri": "data:image/png;base64,aGVsbG8=", "mime": "image/png"}
    opencode.assistant(
        "msg_1",
        text("Let me look"),
        tool("read", {"path": "/etc/nginx.conf"}, text("server {"), image, text("}")),
        tool("read", {"path": "/still/going"}, status="running"),
        tool("read", {"path": "/just/starting"}, status="streaming"),
    )

    ingest_opencode(opencode.path, db)

    call, result = db.execute(
        "select uuid, role, timestamp, tool_name, is_tool_result, text, tool_input from events"
        " where uuid like 'msg_1:%' and uuid != 'msg_1:0' order by offset"
    ).fetchall()
    assert call[:-1] == (
        "msg_1:1", "assistant", "2026-12-23T04:26:40.100Z", "read", 0, "read\npath: /etc/nginx.conf",
    )
    assert json.loads(call[-1]) == [{"name": "read", "input": {"path": "/etc/nginx.conf"}}]
    assert result == ("msg_1:1:result", "user", "2026-12-23T04:26:40.250Z", None, 1, "server {\n}", None)


def test_a_failed_tool_call_keeps_its_output_and_the_error_message(opencode, db):
    opencode.session()
    error = {"type": "tool.failed", "message": "permission denied"}
    opencode.assistant(
        "msg_1",
        tool("read", {"path": "/a"}, text("half the file"), status="error", error=error),
        tool("read", {"path": "/b"}, status="error", error=error),
    )

    ingest_opencode(opencode.path, db)

    results = [text for text, in db.execute("select text from events where is_tool_result order by offset")]
    assert results == ["half the file\npermission denied", "permission denied"]


def test_a_finished_shell_command_is_stored_with_its_output(opencode, db):
    opencode.session()
    times = {"created": START + 100, "completed": START + 250}
    opencode.message("msg_1", "shell", {
        "command": "pwd", "status": "exited", "output": {"output": "/work/a\n"}, "time": times,
    })
    opencode.message("msg_2", "shell", {"command": "sleep 1", "status": "killed", "time": times})
    opencode.message("msg_3", "shell", {"command": "make", "status": "running", "time": {"created": START}})

    ingest_opencode(opencode.path, db)

    assert db.execute(
        "select uuid, role, timestamp, is_meta, is_tool_result, text from events order by offset"
    ).fetchall() == [
        ("msg_1", "user", "2026-12-23T04:26:40.100Z", 0, 0, "pwd"),
        ("msg_1:result", "user", "2026-12-23T04:26:40.250Z", 0, 1, "/work/a\n"),
        ("msg_2", "user", "2026-12-23T04:26:40.100Z", 0, 0, "sleep 1"),
    ]


@pytest.mark.parametrize("message_type, data", [
    ("compaction", {"status": "completed", "summary": "nginx was discussed"}),
    ("skill", {"name": "tdd", "text": "nginx was discussed"}),
    ("system", {"text": "nginx was discussed"}),
    ("synthetic", {"text": "nginx was discussed", "description": "note"}),
])
def test_text_the_user_did_not_write_is_found_only_with_include_meta(opencode, db, message_type, data):
    opencode.session()
    opencode.message("msg_1", message_type, data)

    ingest_opencode(opencode.path, db)

    assert sessions_search(db, "nginx") == []
    assert [hit["event_uuid"] for hit in sessions_search(db, "nginx", include_meta=True)] == ["msg_1"]


@pytest.mark.parametrize("message_type, data", [
    ("compaction", {"status": "running"}),
    ("compaction", {"status": "failed"}),
    ("idle", {"outcome": "completed"}),
    ("agent-switched", {"agent": "build"}),
    ("model-switched", {"model": {"id": "m"}}),
    ("location-switched", {"directory": "/work/b"}),
    ("something-new", {"text": "from a later OpenCode"}),
])
def test_messages_without_conversation_text_store_nothing(opencode, db, message_type, data):
    opencode.session()
    opencode.message("msg_1", message_type, data)

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == []


def test_calls_to_this_server_are_not_indexed(opencode, db):
    opencode.session()
    opencode.assistant(
        "msg_1", text("before"), tool("agent-memory_sessions_search", {"query": "nginx"}, text("old hit")), text("after"),
    )

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["before", "after"]


@pytest.mark.parametrize("own_call", ["agent-memory.sessions_search", "agent-memory_sessions_search"])
def test_a_script_that_called_this_server_is_not_indexed(opencode, db, own_call):
    opencode.session()
    calls = [{"tool": "other.lookup", "status": "completed"}, {"tool": own_call, "status": "completed"}]
    opencode.assistant(
        "msg_1", text("before"), tool("execute", {"code": "search()"}, text("old hit"), metadata={"toolCalls": calls}),
    )

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["before"]


@pytest.mark.parametrize("state", [
    {}, {"metadata": {}}, {"metadata": {"toolCalls": [{"tool": "other.agent-memory", "status": "completed"}]}},
])
def test_other_scripts_are_indexed(opencode, db, state):
    opencode.session()
    opencode.assistant("msg_1", tool("execute", {"code": "look('agent-memory.x')"}, text("found"), **state))

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["execute\ncode: look('agent-memory.x')", "found"]


@pytest.mark.parametrize("sequence_row_exists", [True, False])
def test_an_unchanged_session_is_not_read_again(opencode, db, sequence_row_exists):
    opencode.session()
    opencode.user("msg_1", "as first read")
    if not sequence_row_exists:
        opencode.conn.execute("delete from event_sequence")
    ingest_opencode(opencode.path, db)

    opencode.edit_silently("msg_1", {"text": "seen only by reading the message again"})
    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["as first read"]


def test_a_change_is_noticed_without_a_sequence_row(opencode, db):
    opencode.session()
    opencode.conn.execute("delete from event_sequence")
    opencode.message("msg_1", "user", {"text": "first"}, seq=1)
    ingest_opencode(opencode.path, db)
    opencode.message("msg_2", "user", {"text": "second"}, seq=2)

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["first", "second"]


def test_a_database_reached_by_two_paths_is_indexed_once(opencode, db, tmp_path):
    opencode.session()
    opencode.user("msg_1", "hello")
    link = tmp_path / "link"
    link.symlink_to(opencode.path.parent)

    ingest_opencode(opencode.path, db)
    ingest_opencode(link / "opencode.db", db)

    assert stored_texts(db) == ["hello"]


def test_opencodes_files_are_not_written_to(opencode, db, tmp_path):
    """The last connection to close tidies the log into the database, unless it may only read."""
    opencode.session()
    opencode.user("msg_1", "still in the log")
    copy = tmp_path / "copy" / "opencode.db"
    shutil.copytree(opencode.path.parent, copy.parent)
    log = copy.with_name("opencode.db-wal")
    before = copy.read_bytes(), log.read_bytes()

    ingest_opencode(copy, db)

    assert stored_texts(db) == ["still in the log"]
    assert (copy.read_bytes(), log.read_bytes()) == before


def watch_source(monkeypatch, prepare):
    """Call `prepare` with the connection the next ingest opens to OpenCode's database."""
    connect = sqlite3.connect

    def connect_and_prepare(*args, **kwargs):
        conn = connect(*args, **kwargs)
        prepare(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect_and_prepare)


def test_only_the_session_tables_are_read(opencode, db, monkeypatch):
    opencode.session()
    opencode.session("ses_2", parent="ses_1")
    opencode.assistant("msg_1", text("hello"))
    tables_read = set()

    def note_table(action, table, *_):
        if action == sqlite3.SQLITE_READ:
            tables_read.add(table)
        return sqlite3.SQLITE_OK

    watch_source(monkeypatch, lambda conn: conn.set_authorizer(note_table))
    ingest_opencode(opencode.path, db)

    assert tables_read == {"sqlite_master", "session_v2", "session_message", "session_part", "event_sequence"}


def test_a_message_added_while_its_session_is_being_read_waits_for_the_next_time(opencode, db, monkeypatch):
    opencode.session()
    opencode.user("msg_1", "first")
    added = []

    def add_message(statement):
        if statement.startswith("select id, type, seq") and not added:
            added.append(True)
            opencode.user("msg_2", "second")

    watch_source(monkeypatch, lambda conn: conn.set_trace_callback(add_message))
    ingest_opencode(opencode.path, db)
    assert (added, stored_texts(db)) == ([True], ["first"])

    ingest_opencode(opencode.path, db)
    assert stored_texts(db) == ["first", "second"]


def test_only_what_changed_in_a_session_is_stored_again(opencode, db):
    opencode.session()
    opencode.user("msg_1", "stays the same")
    opencode.user("msg_2", "original wording")
    opencode.assistant("msg_3", text("Let me look"), tool("read", {"path": "/a"}, status="running"))
    ingest_opencode(opencode.path, db)
    row_ids = dict(db.execute("select uuid, id from events"))

    opencode.edit("msg_2", {"text": "better wording"})
    opencode.edit("msg_3", {"content": [text("Let me look"), tool("read", {"path": "/a"}, text("contents"))]})
    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["stays the same", "better wording", "Let me look", "read\npath: /a", "contents"]
    assert sessions_search(db, "original") == []
    assert [hit["event_uuid"] for hit in sessions_search(db, "better")] == ["msg_2"]
    now = dict(db.execute("select uuid, id from events"))
    assert (now["msg_1"], now["msg_3:0"]) == (row_ids["msg_1"], row_ids["msg_3:0"])


def test_a_renamed_and_moved_session_is_updated_without_rewriting_its_events(opencode, db):
    opencode.session(directory="/work/old", title="Old title")
    opencode.user("msg_1", "hello")
    ingest_opencode(opencode.path, db)
    row_ids = db.execute("select id from events").fetchall()

    opencode.conn.execute("update session_v2 set directory = '/work/new', title = 'New title'")
    ingest_opencode(opencode.path, db)

    assert [(s["project"], s["title"]) for s in sessions_list(db)] == [("-work-new", "New title")]
    assert db.execute("select id from events").fetchall() == row_ids


def test_a_title_that_is_not_valid_utf8_is_stored_and_does_not_cause_a_new_read_every_time(opencode, db):
    opencode.session()
    opencode.conn.execute("update session_v2 set title = cast(x'6f6b20ff' as text)")
    opencode.user("msg_1", "as first read")
    ingest_opencode(opencode.path, db)
    opencode.edit_silently("msg_1", {"text": "changed"})

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["as first read"]
    assert sessions_list(db)[0]["title"] == "ok \ufffd"


def test_reverted_messages_stay_searchable_and_apart_from_the_transcript(opencode, db):
    opencode.session()
    opencode.user("msg_1", "kept")
    opencode.user("msg_2", "reverted question")
    opencode.assistant("msg_3", text("reverted answer"))
    ingest_opencode(opencode.path, db)

    opencode.remove("msg_2", "msg_3")
    opencode.user("msg_4", "asked again")
    ingest_opencode(opencode.path, db)

    def reverted():
        return db.execute("select uuid, offset from events where offset < 0 order by offset").fetchall()

    set_aside = reverted()
    assert [uuid for uuid, _ in set_aside] == ["msg_2", "msg_3:0"]
    assert stored_texts(db) == ["reverted question", "reverted answer", "kept", "asked again"]
    assert {hit["event_uuid"] for hit in sessions_search(db, "reverted")} == {"msg_2", "msg_3:0"}
    for number in range(5, 8):
        opencode.user(f"msg_{number}", "more")
        ingest_opencode(opencode.path, db)
        assert reverted() == set_aside


def test_a_deleted_session_stays_in_the_index(opencode, db):
    opencode.session()
    opencode.user("msg_1", "hello")
    ingest_opencode(opencode.path, db)

    opencode.remove("msg_1")
    opencode.conn.execute("delete from session_v2")
    ingest_opencode(opencode.path, db)

    assert [e["text"] for e in sessions_read(db, "ses_1")] == ["hello"]


def test_an_event_that_comes_back_has_one_row_at_its_normal_offset(opencode, db):
    opencode.session()
    opencode.user("msg_1", "first")
    opencode.user("msg_2", "comes back")
    ingest_opencode(opencode.path, db)
    before = db.execute("select uuid, offset, text from events order by offset").fetchall()
    message = opencode.conn.execute("select * from session_message where id = 'msg_2'").fetchone()
    opencode.remove("msg_2")
    ingest_opencode(opencode.path, db)
    assert stored_texts(db) == ["comes back", "first"]

    with opencode.change("ses_1"):
        opencode.conn.execute("insert into session_message values (?,?,?,?,?,?,?)", message)
    ingest_opencode(opencode.path, db)

    assert db.execute("select uuid, offset, text from events order by offset").fetchall() == before


def before_write_lock(conn, action):
    """Run `action` once, at the moment `conn` is about to take the index's write lock."""
    actions = [action]

    def on_statement(sql):
        if sql == "begin immediate" and actions:
            actions.pop()()

    conn.set_trace_callback(on_statement)


def test_a_change_made_while_waiting_for_the_lock_is_not_read_twice(opencode, db):
    opencode.session()
    opencode.user("msg_1", "first")
    before_write_lock(db, lambda: opencode.user("msg_2", "as first read"))
    ingest_opencode(opencode.path, db)
    opencode.edit_silently("msg_2", {"text": "seen only by reading the message again"})

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["first", "as first read"]


def test_a_session_another_server_just_ingested_is_not_read_again(opencode, db, db_path):
    opencode.session()
    opencode.user("msg_1", "as first read")

    def other_server():
        ingest_opencode(opencode.path, open_db(db_path))
        opencode.edit_silently("msg_1", {"text": "seen only by reading the message again"})

    before_write_lock(db, other_server)
    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["as first read"]


def test_two_servers_can_ingest_a_changing_session(opencode, db_path):
    opencode.session()
    opencode.user("msg_0", "version 0")
    open_db(db_path).close()
    done = threading.Event()

    def serve():
        conn = open_db(db_path)
        while not done.is_set():
            ingest_opencode(opencode.path, conn)
        ingest_opencode(opencode.path, conn)
        conn.close()

    with ThreadPoolExecutor() as pool:
        servers = [pool.submit(serve) for _ in range(2)]
        try:
            for number in range(1, 40):
                opencode.edit("msg_0", {"text": f"version {number}"})
                opencode.assistant(f"msg_{number}", text(f"answer {number}"))
        finally:
            done.set()
        for server in servers:
            server.result(timeout=30)

    assert stored_texts(open_db(db_path)) == ["version 39", *(f"answer {number}" for number in range(1, 40))]


def test_subagents_belong_to_the_topmost_session(opencode, db):
    opencode.session("ses_1", directory="/work/a", title="Main title")
    opencode.user("msg_1", "main question", session_id="ses_1")
    opencode.session("ses_2", directory="/work/a/sub", title="Subagent title", parent="ses_1")
    opencode.user("msg_2", "subagent question", session_id="ses_2")
    opencode.session("ses_3", directory="/work/a/sub", title="Nested title", parent="ses_2")
    opencode.user("msg_3", "nested question", session_id="ses_3")

    ingest_opencode(opencode.path, db)

    assert [(s["project"], s["session_id"], s["title"], s["event_count"]) for s in sessions_list(db)] == [
        ("-work-a", "ses_1", "Main title", 3),
    ]
    assert {(e["text"], e["is_sidechain"]) for e in sessions_read(db, "ses_1")} == {
        ("main question", False), ("subagent question", True), ("nested question", True),
    }

    opencode.conn.execute("update session_v2 set directory = '/work/moved' where id = 'ses_1'")
    ingest_opencode(opencode.path, db)

    assert [(s["project"], s["event_count"]) for s in sessions_list(db)] == [("-work-moved", 3)]


def test_a_known_subagent_keeps_its_place_when_its_parent_is_deleted(opencode, db):
    opencode.session("ses_1", directory="/work/a")
    opencode.session("ses_2", directory="/work/a", parent="ses_1")
    opencode.session("ses_3", directory="/work/a/sub", parent="ses_2")
    opencode.user("msg_1", "first", session_id="ses_3")
    ingest_opencode(opencode.path, db)

    opencode.conn.execute("delete from session_v2 where id in ('ses_1', 'ses_2')")
    opencode.user("msg_2", "second", session_id="ses_3")
    ingest_opencode(opencode.path, db)

    assert [(s["project"], s["session_id"], s["event_count"]) for s in sessions_list(db)] == [("-work-a", "ses_1", 2)]


def test_a_new_subagent_without_its_parent_goes_to_the_last_known_ancestor(opencode, db):
    opencode.session("ses_3", directory="/work/a/sub", parent="ses_2")
    opencode.user("msg_1", "hello", session_id="ses_3")

    ingest_opencode(opencode.path, db)

    assert [(s["project"], s["session_id"]) for s in sessions_list(db)] == [("-work-a-sub", "ses_2")]


def test_sessions_that_are_each_others_parent_do_not_hang(opencode, db):
    opencode.session("ses_1", parent="ses_2")
    opencode.session("ses_2", parent="ses_1")
    opencode.user("msg_1", "hello", session_id="ses_1")

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["hello"]


def test_a_session_deleted_while_waiting_for_the_lock_is_passed_over(opencode, db):
    opencode.session("ses_1")
    opencode.session("ses_2")
    opencode.user("msg_1", "still here", session_id="ses_2")
    before_write_lock(db, lambda: opencode.conn.execute("delete from session_v2 where id = 'ses_1'"))

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["still here"]


def test_malformed_messages_and_parts_are_kept_aside_once_and_the_rest_is_indexed(opencode, db):
    opencode.session()
    opencode.user("msg_1", "before")
    opencode.message("msg_2", "user", {"no text": True})
    opencode.message("msg_3", "assistant", ["not", "an", "object"])
    opencode.message("msg_4", "shell", {"command": "ls", "status": "exited", "time": {"created": 10 ** 30}})
    opencode.assistant("msg_5", {"type": "text", "text": 5}, "not an object", text("inline survives"))
    opencode.part("msg_5", 0, {"type": "tool", "id": "call_1", "name": "read"})
    opencode.part("msg_5", 1, text("part survives"))
    ingest_opencode(opencode.path, db)

    opencode.user("msg_6", "after")
    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["before", "part survives", "inline survives", "after"]
    assert [json.loads(raw) for raw, in db.execute("select raw from skipped_lines order by offset")] == [
        {"no text": True},
        ["not", "an", "object"],
        {"command": "ls", "status": "exited", "time": {"created": 10 ** 30}},
        {"type": "tool", "id": "call_1", "name": "read"},
        {"type": "text", "text": 5},
        "not an object",
    ]


def test_a_malformed_message_does_not_hide_the_parts_stored_outside_it(opencode, db):
    opencode.session()
    opencode.message("msg_1", "assistant", {"content": None})
    opencode.part("msg_1", 0, {"type": "tool"})
    opencode.part("msg_1", 1, text("part survives"))

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["part survives"]
    assert [json.loads(raw) for raw, in db.execute("select raw from skipped_lines order by offset")] == [
        {"type": "tool"}, {"content": None},
    ]


def test_an_event_keeps_its_good_copy_when_its_row_becomes_malformed(opencode, db):
    opencode.session()
    opencode.user("msg_1", "good question")
    opencode.assistant("msg_2", text("good answer"), tool("read", {"path": "/a"}, text("good output")))
    ingest_opencode(opencode.path, db)
    before = db.execute("select uuid, offset, text from events order by offset").fetchall()

    opencode.edit("msg_1", {"text": None})
    opencode.edit("msg_2", {"content": [text(None), {"type": "tool"}]})
    ingest_opencode(opencode.path, db)
    opencode.edit("msg_2", "broken altogether")
    ingest_opencode(opencode.path, db)

    assert db.execute("select uuid, offset, text from events order by offset").fetchall() == before


@pytest.mark.parametrize("created", [3 * 10 ** 20, 10 ** 30, -(10 ** 17), float("nan"), "noon"])
def test_an_impossible_time_does_not_stop_the_ingest(opencode, db, created):
    opencode.session()
    opencode.message("msg_1", "shell", {"command": "ls", "status": "exited", "time": {"created": created}})
    opencode.user("msg_2", "after")

    ingest_opencode(opencode.path, db)

    assert stored_texts(db) == ["after"]
    assert db.execute("select count(*) from skipped_lines").fetchone() == (1,)


def test_a_tool_name_with_half_an_emoji_does_not_stop_the_ingest(opencode, db):
    opencode.session()
    opencode.assistant("msg_1", tool("odd\ud83d", {}, text("output")))

    ingest_opencode(opencode.path, db)

    assert db.execute("select tool_name from events order by offset").fetchall() == [("odd\ufffd",), (None,)]


def test_no_opencode_database_is_not_a_problem(tmp_path, db):
    assert ingest_opencode(tmp_path / "not installed" / "opencode.db", db) == IngestResult(partial=False)
    assert not (tmp_path / "not installed").exists()


def test_a_database_without_version_2_sessions_is_not_a_problem(opencode, db):
    opencode.conn.execute("drop table session_v2")

    assert ingest_opencode(opencode.path, db) == IngestResult(partial=False)


def test_a_file_that_is_not_a_database_counts_as_unreadable(tmp_path, db):
    path = tmp_path / "opencode.db"
    path.write_text("not a database, and longer than the header SQLite looks at" * 20)

    assert ingest_opencode(path, db) == IngestResult(partial=False, unreadable_files=1)


def test_a_session_that_cannot_be_read_leaves_the_index_as_it_was_and_unlocked(opencode, db, db_path):
    opencode.session()
    opencode.user("msg_1", "hello")
    ingest_opencode(opencode.path, db)
    opencode.user("msg_2", "never read")
    before_write_lock(db, lambda: opencode.conn.execute("alter table session_message rename column data to other"))

    assert ingest_opencode(opencode.path, db) == IngestResult(partial=False, unreadable_files=1)

    assert stored_texts(db) == ["hello"]
    other = open_db(db_path)
    other.execute("pragma busy_timeout = 0")
    other.execute("begin immediate")


def test_a_locked_index_is_not_blamed_on_opencode(opencode, db, db_path):
    opencode.session()
    opencode.user("msg_1", "hello")
    db.execute("pragma busy_timeout = 0")
    other = open_db(db_path)
    other.execute("begin immediate")

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        ingest_opencode(opencode.path, db)


def test_a_folder_that_may_not_be_read_counts_as_unreadable(opencode, db):
    folder = opencode.path.parent
    folder.chmod(0)
    try:
        assert ingest_opencode(opencode.path, db) == IngestResult(partial=False, unreadable_files=1)
    finally:
        folder.chmod(0o700)


def test_the_most_recently_used_session_is_read_first(opencode, db):
    opencode.session("ses_1", updated=START + 2000)
    opencode.session("ses_2", updated=START + 3000)
    opencode.session("ses_3", updated=START + 1000)

    ingest_opencode(opencode.path, db)

    read = [session_id for session_id, in db.execute("select session_id from files order by id")]
    assert read == ["ses_2", "ses_1", "ses_3"]


def test_each_call_makes_progress_when_the_time_budget_has_run_out(opencode, db):
    for number in range(3):
        opencode.session(f"ses_{number}")
        opencode.user(f"msg_{number}", "hello", session_id=f"ses_{number}")

    results = [ingest_opencode(opencode.path, db, budget_seconds=0).partial for _ in range(4)]

    assert results == [True, True, False, False]
    assert stored_texts(db) == ["hello"] * 3
