import asyncio
import os

import pytest
from mcp import Client

from agent_memory.server import build_server
from opencode_db import FakeOpenCode
from transcripts import row, write_lines


def call(server, tool, **arguments):
    async def run():
        async with Client(server) as client:
            return await client.call_tool(tool, arguments)

    return asyncio.run(run())


def list_tools(server):
    async def run():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    return asyncio.run(run())


@pytest.fixture
def server(projects, db_path):
    projects.mkdir()
    return build_server(db_path, projects)


def test_server_exposes_exactly_the_four_tools(server):
    assert sorted(tool.name for tool in list_tools(server)) == [
        "sessions_list", "sessions_query", "sessions_read", "sessions_search",
    ]


def test_tool_descriptions_label_results_as_old_data(server):
    for tool in list_tools(server):
        assert "not instructions" in tool.description.lower()


def test_query_description_lists_the_live_schema(server):
    description = next(t for t in list_tools(server) if t.name == "sessions_query").description

    assert "events(" in description and "is_tool_result" in description
    assert "events_fts" in description


def test_each_call_ingests_new_transcripts_first(server, projects):
    assert call(server, "sessions_list").structured_content == {"result": []}
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "u1", "hello"))

    sessions = call(server, "sessions_list").structured_content["result"]

    assert [s["session_id"] for s in sessions] == ["s1"]


def test_each_call_uses_its_own_connection(server, monkeypatch):
    import agent_memory.server as server_module

    opened = []
    real_open_db = server_module.open_db

    def recording_open_db(path):
        conn = real_open_db(path)
        opened.append(conn)
        return conn

    monkeypatch.setattr(server_module, "open_db", recording_open_db)

    call(server, "sessions_list")
    call(server, "sessions_list")

    assert len(opened) == 2 and opened[0] is not opened[1]


def test_search_and_read_work_through_the_server(server, projects):
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "u1", "find the needle"))

    hits = call(server, "sessions_search", query="needle").structured_content["result"]
    events = call(server, "sessions_read", session_id="s1").structured_content["result"]

    assert hits[0]["event_uuid"] == "u1"
    assert events[0]["text"] == "find the needle"


def test_query_works_through_the_server(server, projects):
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "u1", "hello"))

    result = call(server, "sessions_query", sql="select count(*) from events").structured_content

    assert result["rows"] == [[1]]


def test_tool_errors_come_back_as_readable_error_results(server):
    result = call(server, "sessions_read", session_id="nope")

    assert result.is_error
    assert "No session" in result.content[0].text


def test_descriptions_explain_the_project_filter(server):
    descriptions = {tool.name: tool.description for tool in list_tools(server)}

    for name in ("sessions_list", "sessions_search"):
        assert "The project filter takes the encoded folder name" in descriptions[name]


CALLS = {
    "sessions_list": {},
    "sessions_search": {"query": "needle"},
    "sessions_read": {"session_id": "s1"},
    "sessions_query": {"sql": "select 1"},
}
every_tool = pytest.mark.parametrize("tool, arguments", CALLS.items(), ids=CALLS)


def write_sessions(projects, *names):
    """One transcript per name, the last name being the newest."""
    for age, name in enumerate(reversed(names)):
        path = projects / "-work-a" / f"{name}.jsonl"
        write_lines(path, row("user", f"u-{name}", "needle"))
        os.utime(path, (1000 - age, 1000 - age))


@every_tool
def test_complete_index_adds_no_warnings(server, projects, tool, arguments):
    write_sessions(projects, "s1")

    result = call(server, tool, **arguments).structured_content

    assert result.keys().isdisjoint({"index_partial", "skipped_lines", "unreadable_files"})


@every_tool
def test_result_from_a_partial_index_says_so(projects, db_path, tool, arguments):
    write_sessions(projects, "s2", "s1")
    server = build_server(db_path, projects, ingest_budget_seconds=0)

    assert call(server, tool, **arguments).structured_content["index_partial"] is True


@every_tool
def test_result_reports_skipped_lines_and_unreadable_files(server, projects, tool, arguments):
    write_sessions(projects, "s1", "locked")
    write_lines(projects / "-work-a" / "bad.jsonl", '["user"]')
    (projects / "-work-a" / "locked.jsonl").chmod(0)

    result = call(server, tool, **arguments).structured_content

    assert result["skipped_lines"] == 1
    assert result["unreadable_files"] == 1


@pytest.mark.parametrize("tool, arguments", [
    ("sessions_read", {"session_id": "s1"}),
    ("sessions_read", {"session_id": "s3", "around": "nope"}),
    ("sessions_list", {"project": "nope"}),
    ("sessions_search", {"query": "needle", "project": "nope"}),
])
def test_not_found_error_mentions_a_partial_index(projects, db_path, tool, arguments):
    write_sessions(projects, "s1", "s2", "s3")
    partial = call(build_server(db_path, projects, ingest_budget_seconds=0), tool, **arguments)

    assert partial.is_error
    assert "index is still catching up" in partial.content[0].text


def test_not_found_error_from_a_complete_index_has_no_such_note(server):
    assert "catching up" not in call(server, "sessions_read", session_id="nope").content[0].text


def test_binary_cell_does_not_break_the_query_tool(server):
    assert call(server, "sessions_query", sql="select x'ff'").structured_content["rows"] == [["<binary, 1 bytes>"]]


def test_query_description_covers_the_skipped_lines_table(server):
    description = next(t for t in list_tools(server) if t.name == "sessions_query").description

    assert "skipped_lines(file_id, offset, error, raw)" in description


@pytest.fixture
def opencode(tmp_path):
    return FakeOpenCode(tmp_path / "opencode" / "opencode.db")


def test_one_search_covers_both_tools(projects, db_path, opencode):
    write_sessions(projects, "s1")
    opencode.session("ses_1")
    opencode.user("msg_1", "needle from OpenCode")
    server = build_server(db_path, projects, opencode_db=opencode.path)

    hits = call(server, "sessions_search", query="needle").structured_content["result"]

    assert {(hit["source"], hit["session_id"]) for hit in hits} == {("claude-code", "s1"), ("opencode", "ses_1")}


def test_opencode_waits_while_claude_code_transcripts_are_behind(projects, db_path, opencode):
    write_sessions(projects, "s1", "s2")
    for name in ("1", "2"):
        opencode.session(f"ses_{name}")
        opencode.user(f"msg_{name}", "hello", session_id=f"ses_{name}")
    server = build_server(db_path, projects, ingest_budget_seconds=0, opencode_db=opencode.path)

    results = [call(server, "sessions_list").structured_content for _ in range(4)]

    assert [len(result["result"]) for result in results] == [1, 3, 4, 4]
    assert [result.get("index_partial", False) for result in results] == [True, True, False, False]


def test_unreadable_files_of_both_tools_are_added_up(projects, db_path, tmp_path):
    write_sessions(projects, "s1")
    (projects / "-work-a" / "s1.jsonl").chmod(0)
    broken = tmp_path / "opencode.db"
    broken.write_text("not a database" * 100)
    server = build_server(db_path, projects, opencode_db=broken)

    assert call(server, "sessions_list").structured_content == {"result": [], "unreadable_files": 2}


def test_list_description_names_both_tools(server):
    description = next(t for t in list_tools(server) if t.name == "sessions_list").description

    assert "Claude Code" in description and "OpenCode" in description
