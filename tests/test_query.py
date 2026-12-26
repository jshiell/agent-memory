import pytest

from agent_memory.ingest import ingest
from agent_memory.tools import sessions_query
from transcripts import row, write_lines

RUNAWAY = "with recursive c(x) as (select 1 union all select x + 1 from c) select count(*) from c"


@pytest.fixture
def indexed(projects, db, db_path):
    write_lines(
        projects / "-work-a" / "s1.jsonl",
        row("user", "u1", "hello world"),
        row("assistant", "a1", "goodbye world"),
    )
    ingest(projects, db)
    return db_path


def test_query_returns_columns_and_rows(indexed):
    result = sessions_query(indexed, "select uuid, role from events order by uuid")

    assert result["columns"] == ["uuid", "role"]
    assert result["rows"] == [["a1", "assistant"], ["u1", "user"]]
    assert result["truncated"] is False


def test_query_can_use_full_text_search(indexed):
    result = sessions_query(indexed, "select rowid from events_fts where events_fts match 'goodbye'")

    assert len(result["rows"]) == 1


@pytest.mark.parametrize("sql", [
    "delete from events",
    "insert into own_tool_calls(tool_use_id) values ('x')",
    "drop table events",
    "update files set title = 'x'",
    "attach database ':memory:' as other",
    "pragma user_version = 5",
    "create table t(x)",
])
def test_query_rejects_anything_but_reads(indexed, sql):
    with pytest.raises(ValueError, match="read-only|not authorized|not allowed"):
        sessions_query(indexed, sql)

    assert sessions_query(indexed, "select count(*) from events")["rows"] == [[2]]


def test_query_rejects_multiple_statements(indexed):
    with pytest.raises(ValueError, match="one statement"):
        sessions_query(indexed, "select 1; select 2")


def test_query_caps_the_number_of_rows(indexed):
    sql = "with recursive c(x) as (select 1 union all select x + 1 from c where x < 500) select x from c"

    result = sessions_query(indexed, sql, max_rows=200)

    assert len(result["rows"]) == 200
    assert result["truncated"] is True


def test_query_caps_cell_size(indexed):
    result = sessions_query(indexed, "select text from events where uuid = 'u1'", max_cell_chars=5)

    assert result["rows"] == [["hello"]]


def test_query_stops_a_runaway_recursive_statement(indexed):
    with pytest.raises(ValueError, match="time budget"):
        sessions_query(indexed, RUNAWAY, budget_seconds=0.2)


def test_query_reports_sql_errors_readably(indexed):
    with pytest.raises(ValueError, match="no such table"):
        sessions_query(indexed, "select * from nope")


def test_binary_cells_are_described_not_returned(indexed):
    assert sessions_query(indexed, "select x'ff00', cast('abc' as blob)")["rows"] == [
        ["<binary, 2 bytes>", "<binary, 3 bytes>"]
    ]


def test_query_flags_shortened_cells(indexed):
    sql = "select text from events where uuid = 'u1'"

    assert sessions_query(indexed, sql, max_cell_chars=5)["cells_truncated"] is True
    assert sessions_query(indexed, sql)["cells_truncated"] is False


def test_query_with_a_placeholder_reports_the_real_problem(indexed):
    with pytest.raises(ValueError, match="binding") as error:
        sessions_query(indexed, "select ?")

    assert "one statement" not in str(error.value)
