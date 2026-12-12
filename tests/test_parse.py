from agent_memory.parse import parse_event


def assistant_row(content, **extra):
    row = {
        "type": "assistant",
        "uuid": "u1",
        "parentUuid": "u0",
        "sessionId": "s1",
        "timestamp": "2026-12-12T18:37:27.886Z",
        "cwd": "/work",
        "gitBranch": "main",
        "isSidechain": False,
        "message": {"id": "msg_1", "role": "assistant", "content": content},
    }
    row.update(extra)
    return row


def test_assistant_text_block_becomes_event():
    event = parse_event(assistant_row([{"type": "text", "text": "hello"}]))

    assert event.uuid == "u1"
    assert event.parent_uuid == "u0"
    assert event.message_id == "msg_1"
    assert event.role == "assistant"
    assert event.timestamp == "2026-12-12T18:37:27.886Z"
    assert event.cwd == "/work"
    assert event.git_branch == "main"
    assert event.is_sidechain is False
    assert event.is_meta is False
    assert event.text == "hello"


def test_non_conversation_rows_are_ignored():
    for row_type in ["api-request", "mode", "attachment", "ai-title"]:
        assert parse_event({"type": row_type, "uuid": "x"}) is None


def test_api_request_blob_is_ignored_even_with_user_role():
    row = {
        "type": "api-request-blob",
        "message": {"role": "user", "content": "system prompt"},
    }

    assert parse_event(row) is None
