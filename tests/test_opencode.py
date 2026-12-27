import pytest

from agent_memory.opencode import ingest_opencode
from agent_memory.tools import sessions_list, sessions_read
from opencode_db import FakeOpenCode, reasoning, text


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
