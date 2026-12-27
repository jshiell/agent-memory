import json

import pytest

from agent_memory.ingest import ingest
from agent_memory.tools import sessions_list, sessions_read, sessions_search
from transcripts import ai_title_row, custom_title_row, row, tool_result_row, tool_use_row, write_lines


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


def _numbered_session(projects, db, n=10):
    write_lines(
        projects / "-work-a" / "s1.jsonl",
        *[row("user" if i % 2 == 0 else "assistant", f"e{i}", f"text {i}",
              timestamp=f"2026-03-01T00:00:{i:02d}Z") for i in range(n)],
    )
    ingest(projects, db)


def test_read_returns_the_session_from_the_start_in_order(projects, db):
    _numbered_session(projects, db)

    events = sessions_read(db, "s1", count=3)

    assert [e["event_uuid"] for e in events] == ["e0", "e1", "e2"]
    assert events[0]["role"] == "user"
    assert events[0]["text"] == "text 0"
    assert events[0]["truncated"] is False


def test_read_windows_around_an_event(projects, db):
    _numbered_session(projects, db)

    events = sessions_read(db, "s1", around="e5", count=5)

    assert [e["event_uuid"] for e in events] == ["e3", "e4", "e5", "e6", "e7"]


def test_read_window_clamps_at_the_session_edges(projects, db):
    _numbered_session(projects, db)

    assert [e["event_uuid"] for e in sessions_read(db, "s1", around="e0", count=3)] == ["e0", "e1", "e2"]
    assert [e["event_uuid"] for e in sessions_read(db, "s1", around="e9", count=3)] == ["e7", "e8", "e9"]


def test_read_caps_long_text_and_flags_it(projects, db):
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "u1", "x" * 50))
    ingest(projects, db)

    event = sessions_read(db, "s1", max_chars=10)[0]

    assert event["text"] == "x" * 10
    assert event["truncated"] is True


def test_read_orders_subagent_events_by_time_within_the_session(projects, db):
    write_lines(
        projects / "-work-a" / "s1.jsonl",
        row("user", "u1", "first", timestamp="2026-03-01T00:00:01Z"),
        row("assistant", "u3", "third", timestamp="2026-03-01T00:00:03Z"),
    )
    write_lines(
        projects / "-work-a" / "s1" / "subagents" / "agent-1.jsonl",
        row("assistant", "u2", "second", timestamp="2026-03-01T00:00:02Z", isSidechain=True),
    )
    ingest(projects, db)

    assert [e["event_uuid"] for e in sessions_read(db, "s1")] == ["u1", "u2", "u3"]


def test_read_of_an_unknown_session_or_event_raises_a_readable_error(projects, db):
    _numbered_session(projects, db)

    with pytest.raises(ValueError, match="No session"):
        sessions_read(db, "nope")
    with pytest.raises(ValueError, match="No event"):
        sessions_read(db, "s1", around="nope")


def test_search_with_an_unusable_query_raises_a_readable_error(projects, db):
    _search_fixture(projects, db)

    with pytest.raises(ValueError, match="search query"):
        sessions_search(db, "   ")


def _read_order(db):
    return [event["event_uuid"] for event in sessions_read(db, "s1")]


def at(second):
    return f"2026-03-01T00:00:{second:02d}Z"


def test_read_keeps_file_order_when_timestamps_are_missing_or_out_of_order(projects, db):
    write_lines(
        projects / "-work-a" / "s1.jsonl",
        row("user", "m1", timestamp=at(1)),
        row("user", "m2", timestamp=at(5)),
        row("user", "m3", timestamp=at(4)),
        row("user", "m4", timestamp=None),
        row("user", "m5", timestamp=at(9)),
    )
    write_lines(
        projects / "-work-a" / "s1" / "subagents" / "agent-1.jsonl",
        row("assistant", "s1", timestamp=None),
        row("assistant", "s2", timestamp=at(7)),
    )
    ingest(projects, db)

    assert _read_order(db) == ["m1", "m2", "m3", "m4", "s1", "s2", "m5"]


def test_read_puts_the_main_file_first_when_timestamps_tie(projects, db):
    write_lines(projects / "-work-a" / "s1" / "subagents" / "agent-1.jsonl", row("assistant", "sub", timestamp=at(1)))
    ingest(projects, db)
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "main", timestamp=at(1)))
    ingest(projects, db)

    assert _read_order(db) == ["main", "sub"]


def test_read_places_vanished_events_by_time_without_moving_current_ones(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(path, row("user", "a", timestamp=at(1)), row("user", "gone", timestamp=at(8)))
    ingest(projects, db)
    write_lines(path, row("user", "a", timestamp=at(1)), row("user", "b", timestamp=at(3)), row("user", "c", timestamp=at(9)))
    ingest(projects, db)

    assert _read_order(db) == ["a", "b", "gone", "c"]


def test_title_chosen_by_the_user_wins_over_a_later_ai_title(projects, db):
    write_lines(
        projects / "-work-a" / "s1.jsonl",
        row("user", "u1", "raw prompt"),
        custom_title_row("My title"),
        ai_title_row("Generated title"),
    )
    ingest(projects, db)

    assert sessions_list(db)[0]["title"] == "My title"


def test_title_prefers_a_prompt_from_the_main_file_over_an_earlier_subagent_prompt(projects, db):
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "u1", "human question", timestamp=at(9)))
    write_lines(
        projects / "-work-a" / "s1" / "subagents" / "agent-1.jsonl",
        row("user", "p1", "subagent instructions", timestamp=at(1)),
    )
    ingest(projects, db)

    assert sessions_list(db)[0]["title"] == "human question"


@pytest.mark.parametrize("value", [-1, 0, 201])
def test_out_of_range_limits_are_rejected(projects, db, value):
    _numbered_session(projects, db)

    with pytest.raises(ValueError, match="limit must be between 1 and 200"):
        sessions_list(db, limit=value)
    with pytest.raises(ValueError, match="limit must be between 1 and 200"):
        sessions_search(db, "text", limit=value)
    with pytest.raises(ValueError, match="count must be between 1 and 200"):
        sessions_read(db, "s1", count=value)


def test_max_chars_below_one_is_rejected(projects, db):
    _numbered_session(projects, db)

    with pytest.raises(ValueError, match="max_chars must be at least 1"):
        sessions_read(db, "s1", max_chars=0)


@pytest.mark.parametrize("given", ["my_app", "MY_APP", "/Users/x/Projects/my_app", "/Users/x/Projects/my_app/"])
def test_unknown_project_suggests_indexed_names(projects, db, given):
    for project in ("-Users-x-Projects-my_app", "-Users-x-Projects-myxapp"):
        write_lines(projects / project / "s1.jsonl", row("user", "u1", "hello"))
    ingest(projects, db)

    for call in (lambda: sessions_list(db, project=given), lambda: sessions_search(db, "hello", project=given)):
        with pytest.raises(ValueError, match="No project") as error:
            call()
        assert "-Users-x-Projects-my_app" in str(error.value)
        assert "myxapp" not in str(error.value)


def test_unknown_project_without_a_match_points_to_sessions_list(projects, db):
    _numbered_session(projects, db)

    with pytest.raises(ValueError, match="sessions_list"):
        sessions_list(db, project="nothing-like-it")


def test_words_on_later_lines_of_a_tool_input_are_found(projects, db):
    block = {"type": "tool_use", "id": "t1", "name": "Write", "input": {"content": "alpha\nbravo\tcharlie café"}}
    line = json.dumps({"type": "assistant", "uuid": "a1", "message": {"content": [block]}})
    write_lines(projects / "-work-a" / "s1.jsonl", line)
    ingest(projects, db)

    for word in ("bravo", "charlie", "café"):
        assert [hit["event_uuid"] for hit in sessions_search(db, word)] == ["a1"]


def test_title_prefers_a_current_prompt_over_one_that_vanished(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(path, row("user", "u1", "old question"), row("user", "u2", "another"))
    ingest(projects, db)
    write_lines(path, row("user", "u3", "new question"))
    ingest(projects, db)

    assert sessions_list(db)[0]["title"] == "new question"


def test_list_and_search_say_which_tool_a_session_came_from(projects, db):
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "u1", "configure nginx"))
    write_lines(projects / "-work-a" / "s2.jsonl", row("user", "u2", "configure apache"))
    ingest(projects, db)
    db.execute("update files set source = 'opencode' where session_id = 's2'")

    expected = {"s1": "claude-code", "s2": "opencode"}
    assert {s["session_id"]: s["source"] for s in sessions_list(db)} == expected
    assert {h["session_id"]: h["source"] for h in sessions_search(db, "configure")} == expected
