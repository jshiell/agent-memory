import asyncio

import pytest
from mcp import Client

from agent_memory.server import build_server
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
