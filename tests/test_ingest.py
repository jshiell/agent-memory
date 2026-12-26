import json
import os
import threading

import pytest

from agent_memory import ingest as ingest_module
from agent_memory.ingest import ingest
from agent_memory.store import open_db
from transcripts import ai_title_row, row, tool_result_row, tool_use_row, write_lines


def test_ingests_conversation_rows_in_file_order_with_ties_on_timestamp(projects, db):
    write_lines(
        projects / "-work-a" / "s1.jsonl",
        row("user", "u1", "first"),
        json.dumps({"type": "api-request", "uuid": "x"}),
        "not json at all",
        row("assistant", "u2", "second"),
        row("user", "u3", "third"),
    )

    ingest(projects, db)

    texts = [r[0] for r in db.execute("select text from events order by file_id, offset")]
    assert texts == ["first", "second", "third"]


def test_appended_lines_are_ingested_without_duplicates(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(path, row("user", "u1", "first"))
    ingest(projects, db)

    with open(path, "a") as handle:
        handle.write(row("assistant", "u2", "second") + "\n")
    ingest(projects, db)
    ingest(projects, db)

    texts = [r[0] for r in db.execute("select text from events order by offset")]
    assert texts == ["first", "second"]


def test_partial_trailing_line_is_deferred_until_complete(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    complete = row("user", "u1", "first") + "\n"
    second = row("assistant", "u2", "second")
    path.parent.mkdir(parents=True)
    path.write_text(complete + second[:20])

    ingest(projects, db)
    assert db.execute("select count(*) from events").fetchone()[0] == 1

    path.write_text(complete + second + "\n")
    ingest(projects, db)

    texts = [r[0] for r in db.execute("select text from events order by offset")]
    assert texts == ["first", "second"]


def test_file_rewritten_with_different_content_is_reingested_from_scratch(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(path, row("user", "u1", "old_alpha"), row("user", "u2", "old_beta"))
    ingest(projects, db)

    write_lines(path, row("user", "u1", "new_alpha"), row("user", "u2", "new_beta"))
    ingest(projects, db)

    texts = [r[0] for r in db.execute("select text from events order by offset")]
    assert texts == ["new_alpha", "new_beta"]
    assert db.execute("select count(*) from events_fts where events_fts match 'old_alpha'").fetchone()[0] == 0
    assert db.execute("select count(*) from events_fts where events_fts match 'new_alpha'").fetchone()[0] == 1


def test_file_truncated_below_stored_offset_is_reingested_and_keeps_its_history(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(path, row("user", "u1", "one"), row("user", "u2", "two"))
    ingest(projects, db)

    write_lines(path, row("user", "u9", "z"))
    ingest(projects, db)

    assert [r[0] for r in db.execute("select text from events order by offset")] == ["one", "two", "z"]
    assert hits(db, "one") == hits(db, "z") == 1
    assert db.execute("select count(*) from files").fetchone()[0] == 1


def test_rows_survive_deletion_of_the_source_file(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(path, row("user", "u1", "remember_me"))
    ingest(projects, db)

    path.unlink()
    ingest(projects, db)

    assert db.execute("select count(*) from events_fts where events_fts match 'remember_me'").fetchone()[0] == 1


def test_concurrent_ingest_from_separate_connections_has_no_duplicates_or_lock_errors(projects, tmp_path):
    for n in range(5):
        write_lines(
            projects / "-work-a" / f"s{n}.jsonl",
            *[row("user", f"u{n}-{i}", f"text {n} {i}") for i in range(50)],
        )
    db_path = tmp_path / "shared" / "index.db"
    errors = []
    barrier = threading.Barrier(4)

    def worker():
        try:
            conn = open_db(db_path)
            barrier.wait(timeout=10)
            ingest(projects, conn)
            conn.close()
        except Exception as error:  # noqa: BLE001 - collected for the assertion
            errors.append(error)
            barrier.abort()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert open_db(db_path).execute("select count(*) from events").fetchone()[0] == 250


def hits(db, word):
    return db.execute("select count(*) from events_fts where events_fts match ?", (word,)).fetchone()[0]


def test_own_tool_calls_and_results_are_not_indexed_even_across_ingest_runs(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(
        path,
        tool_use_row("a1", "t1", "mcp__agent-memory__sessions_search"),
        tool_use_row("a2", "t2", "Bash"),
    )
    ingest(projects, db)

    with open(path, "a") as handle:
        handle.write(tool_result_row("r1", "t1", "echoed_search_hit") + "\n")
        handle.write(tool_result_row("r2", "t2", "visible_output") + "\n")
    ingest(projects, db)

    assert hits(db, "echoed_search_hit") == 0
    assert hits(db, "visible_output") == 1
    assert db.execute("select count(*) from events where tool_name like 'mcp__agent-memory__%'").fetchone()[0] == 0


def test_exhausted_budget_stops_early_and_later_calls_finish_without_duplicates(projects, db):
    for n in range(3):
        write_lines(projects / "-work-a" / f"s{n}.jsonl", row("user", f"u{n}", f"text {n}"))

    first = ingest(projects, db, budget_seconds=0)
    assert first.partial is True
    assert db.execute("select count(*) from events").fetchone()[0] == 1

    second = ingest(projects, db, budget_seconds=0)
    assert second.partial is True
    third = ingest(projects, db, budget_seconds=0)

    assert third.partial is False
    assert db.execute("select count(*) from events").fetchone()[0] == 3


def test_ingest_without_budget_is_never_partial(projects, db):
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "u1", "a"))

    assert ingest(projects, db).partial is False


def test_records_project_and_session_from_the_path(projects, db):
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "u1", "hi"))

    ingest(projects, db)

    assert db.execute("select project, session_id, is_sidechain from files").fetchall() == [("-work-a", "s1", 0)]


def test_nested_subagent_file_belongs_to_the_parent_session_as_sidechain(projects, db):
    write_lines(
        projects / "-work-a" / "s1" / "subagents" / "agent-7.jsonl",
        row("assistant", "a1", "from subagent", isSidechain=True),
    )

    ingest(projects, db)

    assert db.execute("select project, session_id, is_sidechain from files").fetchall() == [("-work-a", "s1", 1)]
    assert db.execute("select is_sidechain from events").fetchone() == (1,)


def test_text_around_a_lone_surrogate_is_searchable(projects, db):
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "u1", "before \ud83d after"))

    ingest(projects, db)

    assert hits(db, "before") == 1
    assert hits(db, "after") == 1


def test_file_that_vanishes_before_it_is_opened_is_skipped(projects, db, monkeypatch):
    doomed = projects / "-work-a" / "s1.jsonl"
    write_lines(doomed, row("user", "u1", "gone"))
    write_lines(projects / "-work-a" / "s2.jsonl", row("user", "u2", "still here"))
    real_listing = ingest_module._newest_first

    def list_then_delete(root):
        listing = real_listing(root)
        doomed.unlink()
        return listing

    monkeypatch.setattr(ingest_module, "_newest_first", list_then_delete)

    result = ingest(projects, db)

    assert result.unreadable_files == 0
    assert db.in_transaction is False
    assert db.execute("select session_id from files").fetchall() == [("s2",)]
    assert hits(db, "still") == 1


def test_file_that_vanishes_while_listing_is_skipped(projects, db):
    write_lines(projects / "-work-a" / "s2.jsonl", row("user", "u2", "still here"))
    (projects / "-work-a" / "s1.jsonl").symlink_to(projects / "gone.jsonl")

    assert ingest(projects, db).unreadable_files == 0
    assert hits(db, "still") == 1


def test_path_that_cannot_be_inspected_is_counted_and_the_rest_are_ingested(projects, db):
    write_lines(projects / "-work-a" / "s2.jsonl", row("user", "u2", "still here"))
    loop = projects / "-work-a" / "loop.jsonl"
    loop.symlink_to(loop)

    assert ingest(projects, db).unreadable_files == 1
    assert hits(db, "still") == 1


def test_files_in_a_folder_that_cannot_be_searched_are_counted(projects, db):
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "u1", "hidden"))
    write_lines(projects / "-work-b" / "s2.jsonl", row("user", "u2", "still here"))
    folder = projects / "-work-a"
    folder.chmod(0o400)
    try:
        result = ingest(projects, db)
    finally:
        folder.chmod(0o700)

    assert result.unreadable_files == 1
    assert hits(db, "still") == 1


def test_unreadable_file_is_counted_and_the_rest_are_ingested(projects, db):
    locked = projects / "-work-a" / "s1.jsonl"
    write_lines(locked, row("user", "u1", "secret"))
    locked.chmod(0)
    write_lines(projects / "-work-a" / "s2.jsonl", row("user", "u2", "readable"))

    result = ingest(projects, db)

    assert result.unreadable_files == 1
    assert db.in_transaction is False
    assert db.execute("select session_id from files").fetchall() == [("s2",)]


BAD_LINES = {
    "repeated uuid": row("user", "before", "again"),
    "null uuid": row("user", None, "x"),
    "not an object": '["user"]',
    "string message": json.dumps({"type": "user", "uuid": "bad", "message": "hi"}),
    "string block": json.dumps({"type": "user", "uuid": "bad", "message": {"content": ["hi"]}}),
    "null tool name": tool_use_row("bad", "t1", None),
    "object as timestamp": row("user", "bad", "x", timestamp={"at": 1}),
    "broken json": '{"type": "user", ',
}


@pytest.mark.parametrize("bad_line", BAD_LINES.values(), ids=BAD_LINES.keys())
def test_bad_line_is_kept_aside_and_everything_else_is_ingested(projects, db, bad_line):
    write_lines(projects / "-work-a" / "s1.jsonl", row("user", "before", "x"), bad_line, row("user", "after", "x"))
    write_lines(projects / "-work-b" / "s2.jsonl", row("user", "other", "x"))

    ingest(projects, db)
    ingest(projects, db)

    assert {r[0] for r in db.execute("select uuid from events")} == {"before", "after", "other"}
    assert db.execute("select raw from skipped_lines").fetchall() == [(bad_line.encode() + b"\n",)]
    assert db.execute("select count(*) from skipped_lines where error = ''").fetchone()[0] == 0


def version(*uuids):
    return [row("user", uuid, f"text_{uuid}") for uuid in uuids]


def stored(db):
    """(uuid, still in the transcript) for every event, vanished ones first."""
    return db.execute("select uuid, offset >= 0 from events order by offset").fetchall()


def test_event_that_vanishes_and_returns_is_stored_once(projects, db):
    path = projects / "-work-a" / "s1.jsonl"

    write_lines(path, *version("a", "b", "c"))
    ingest(projects, db)
    write_lines(path, *version("a", "c"))
    ingest(projects, db)
    assert stored(db) == [("b", 0), ("a", 1), ("c", 1)]
    write_lines(path, *version("a", "b", "c"))
    ingest(projects, db)

    assert stored(db) == [("a", 1), ("b", 1), ("c", 1)]
    assert hits(db, "text_b") == 1


def test_rewrite_seen_half_finished_stores_each_event_once(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(path, *version("a", "b", "c"))
    ingest(projects, db)

    path.write_text("")
    ingest(projects, db)
    assert stored(db) == [("a", 0), ("b", 0), ("c", 0)]
    write_lines(path, *version("a"))
    ingest(projects, db)
    assert stored(db) == [("b", 0), ("c", 0), ("a", 1)]
    write_lines(path, *version("a", "b", "c", "d"))
    ingest(projects, db)

    assert stored(db) == [("a", 1), ("b", 1), ("c", 1), ("d", 1)]


def test_bad_line_in_a_rewrite_does_not_remove_the_event_it_replaces(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(path, *version("a", "b"))
    ingest(projects, db)

    write_lines(path, row("user", "a", "changed", cwd={"not": "text"}))
    ingest(projects, db)

    assert stored(db) == [("a", 0), ("b", 0)]
    assert hits(db, "text_a") == 1


def test_title_survives_a_rewrite(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(path, ai_title_row("Kept title"), *version("a", "b"))
    ingest(projects, db)

    write_lines(path, *version("z"))
    ingest(projects, db)

    assert db.execute("select title from files").fetchall() == [("Kept title",)]


def test_identical_file_with_a_new_inode_leaves_no_duplicates(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(path, *version("a", "b"))
    ingest(projects, db)

    copy = path.with_name("copy.tmp")
    copy.write_bytes(path.read_bytes())
    copy.replace(path)
    ingest(projects, db)

    assert stored(db) == [("a", 1), ("b", 1)]


def test_rewrite_beyond_the_first_4_kb_is_detected(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    long_line = row("user", "long", "z" * 5000)
    write_lines(path, long_line, row("user", "a", "old_tail"))
    ingest(projects, db)

    write_lines(path, long_line, row("user", "a", "new_tail"), row("user", "b", "more"))
    ingest(projects, db)

    assert stored(db) == [("long", 1), ("a", 1), ("b", 1)]
    assert hits(db, "old_tail") == 0
    assert hits(db, "new_tail") == 1


def test_missing_tail_hash_from_a_migrated_index_is_filled_in_not_treated_as_a_rewrite(projects, db):
    path = projects / "-work-a" / "s1.jsonl"
    write_lines(path, *version("a"))
    ingest(projects, db)
    db.execute("update files set tail_hash = ''")
    db.commit()
    event_ids = db.execute("select id from events").fetchall()

    ingest(projects, db)

    assert db.execute("select id from events").fetchall() == event_ids
    assert db.execute("select tail_hash from files").fetchone() != ("",)


def test_newest_transcripts_are_ingested_first(projects, db):
    for name, modified in [("a_old", 1000), ("b_newest", 3000), ("c_middle", 2000)]:
        path = projects / "-work-a" / f"{name}.jsonl"
        write_lines(path, *version(name))
        os.utime(path, (modified, modified))

    ingest(projects, db, budget_seconds=0)
    ingest(projects, db, budget_seconds=0)

    assert [r[0] for r in db.execute("select uuid from events order by id")] == ["b_newest", "c_middle"]
