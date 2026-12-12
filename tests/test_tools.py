import pytest

from agent_memory.ingest import ingest
from agent_memory.tools import sessions_list, sessions_search
from transcripts import ai_title_row, row, tool_result_row, tool_use_row, write_lines


def test_sessions_are_listed_newest_first_with_counts_and_times(projects, db):
    write_lines(
        projects / "-work-a" / "old.jsonl",
        row("user", "o1", "old prompt", timestamp="2026-01-01T00:00:00Z"),
        row("assistant", "o2", "reply", timestamp="2026-01-01T00:05:00Z"),
    )
    write_lines(
        projects / "-work-b" / "new.jsonl",
        row("user", "n1", "new prompt", timestamp="2026-06-01T00:00:00Z"),
    )
    ingest(projects, db)

    sessions = sessions_list(db)

    assert [(s["session_id"], s["project"], s["event_count"]) for s in sessions] == [
        ("new", "-work-b", 1),
        ("old", "-work-a", 2),
    ]
    assert sessions[1]["first_timestamp"] == "2026-01-01T00:00:00Z"
    assert sessions[1]["last_timestamp"] == "2026-01-01T00:05:00Z"


def test_title_prefers_latest_ai_title(projects, db):
    write_lines(
        projects / "-work-a" / "s1.jsonl",
        row("user", "u1", "raw prompt"),
        ai_title_row("First title"),
        ai_title_row("Better title"),
    )
    ingest(projects, db)

    assert sessions_list(db)[0]["title"] == "Better title"


def test_title_falls_back_to_first_human_prompt_skipping_meta_and_tool_results(projects, db):
    write_lines(
        projects / "-work-a" / "s1.jsonl",
        row("user", "u0", "skill expansion", isMeta=True),
        tool_use_row("a1", "t1", "Bash"),
        tool_result_row("r1", "t1", "command output"),
        row("user", "u1", "the real question"),
        row("user", "u2", "later question"),
    )
    ingest(projects, db)

    assert sessions_list(db)[0]["title"] == "the real question"


def test_subagent_events_count_toward_the_parent_session(projects, db):
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "u1", "hi"))
    write_lines(
        projects / "-work-a" / "s1" / "subagents" / "agent-1.jsonl",
        row("assistant", "a1", "sub work", isSidechain=True),
    )
    ingest(projects, db)

    sessions = sessions_list(db)

    assert len(sessions) == 1
    assert sessions[0]["event_count"] == 2


def test_project_filter_and_limit(projects, db):
    for n, project in enumerate(["-work-a", "-work-a", "-work-b"]):
        write_lines(projects / project / f"s{n}.jsonl", row("user", f"u{n}", "x", timestamp=f"2026-0{n + 1}-01T00:00:00Z"))
    ingest(projects, db)

    assert {s["project"] for s in sessions_list(db, project="-work-a")} == {"-work-a"}
    assert len(sessions_list(db, project="-work-a")) == 2
    assert len(sessions_list(db, limit=1)) == 1


def _search_fixture(projects, db):
    write_lines(
        projects / "-work-a" / "s1.jsonl",
        row("user", "u1", "how do I configure the agent-memory server", timestamp="2026-02-01T00:00:00Z"),
        row("assistant", "a1", "edit /etc/app_config.toml", timestamp="2026-02-01T00:01:00Z"),
        row("user", "m1", "configure skill expansion", isMeta=True),
    )
    write_lines(projects / "-work-b" / "s2.jsonl", row("user", "u2", "configure the other thing"))
    ingest(projects, db)


def test_search_returns_hits_with_session_event_snippet_and_timestamp(projects, db):
    _search_fixture(projects, db)

    hits = sessions_search(db, "server", project="-work-a")

    assert len(hits) == 1
    assert hits[0]["session_id"] == "s1"
    assert hits[0]["event_uuid"] == "u1"
    assert hits[0]["timestamp"] == "2026-02-01T00:00:00Z"
    assert "server" in hits[0]["snippet"]


def test_search_filters_by_project(projects, db):
    _search_fixture(projects, db)

    assert {h["project"] for h in sessions_search(db, "configure", project="-work-b")} == {"-work-b"}


def test_search_excludes_meta_rows_by_default(projects, db):
    _search_fixture(projects, db)

    uuids = {h["event_uuid"] for h in sessions_search(db, "configure")}

    assert "m1" not in uuids
    assert {"u1", "u2"} <= uuids


def test_search_survives_punctuation_that_is_fts_syntax(projects, db):
    _search_fixture(projects, db)

    assert [h["event_uuid"] for h in sessions_search(db, "agent-memory")] == ["u1"]
    assert [h["event_uuid"] for h in sessions_search(db, "/etc/app_config.toml")] == ["a1"]


def test_search_with_an_unusable_query_raises_a_readable_error(projects, db):
    _search_fixture(projects, db)

    with pytest.raises(ValueError, match="search query"):
        sessions_search(db, "   ")
