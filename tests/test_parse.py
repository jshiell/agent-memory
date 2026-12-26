import json

from agent_memory.parse import parse_event, parse_title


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


def test_tool_use_block_becomes_name_and_labelled_input():
    block = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}

    event = parse_event(assistant_row([block]))

    assert event.tool_name == "Bash"
    assert event.text == "Bash\ncommand: ls"


def test_thinking_blocks_contribute_nothing():
    blocks = [
        {"type": "thinking", "thinking": "", "signature": "AAAA" * 100},
        {"type": "text", "text": "answer"},
    ]

    assert parse_event(assistant_row(blocks)).text == "answer"


def user_row(content, **extra):
    row = {"type": "user", "uuid": "u2", "message": {"role": "user", "content": content}}
    row.update(extra)
    return row


def test_user_string_content_is_text():
    event = parse_event(user_row("fix the bug"))

    assert event.role == "user"
    assert event.text == "fix the bug"


def test_tool_result_string_content_is_text():
    block = {"type": "tool_result", "tool_use_id": "t1", "content": "file1\nfile2"}

    assert parse_event(user_row([block])).text == "file1\nfile2"


def test_tool_result_list_keeps_only_text_blocks():
    inner = [
        {"type": "text", "text": "visible"},
        {"type": "tool_reference", "tool_name": "Read"},
        {"type": "image", "source": {"type": "base64", "data": "AAAA"}},
    ]
    block = {"type": "tool_result", "tool_use_id": "t1", "content": inner}

    assert parse_event(user_row([block])).text == "visible"


def test_is_meta_flag_is_carried():
    assert parse_event(user_row("skill body", isMeta=True)).is_meta is True


def test_api_request_blob_is_ignored_even_with_user_role():
    row = {
        "type": "api-request-blob",
        "message": {"role": "user", "content": "system prompt"},
    }

    assert parse_event(row) is None


def test_lone_surrogates_in_text_and_titles_are_replaced():
    assert parse_event(user_row("before \ud83d after")).text == "before \ufffd after"
    assert parse_title({"type": "ai-title", "aiTitle": "cut \ud83d off"}) == "cut \ufffd off"


def test_tool_input_values_are_unescaped_and_nested_values_labelled():
    tool_input = {
        "content": "alpha\nbravo\tcafé",
        "edits": [{"old": "x", "new": "y"}],
        "tags": ["one", "two"],
        "count": 3,
        "force": True,
    }

    event = parse_event(assistant_row([{"type": "tool_use", "id": "t1", "name": "Write", "input": tool_input}]))

    assert event.text == (
        "Write\ncontent: alpha\nbravo\tcafé\nold: x\nnew: y\ntags: one\ntags: two\ncount: 3\nforce: true"
    )


def test_original_tool_input_is_kept_as_json():
    blocks = [
        {"type": "text", "text": "running"},
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
        {"type": "tool_use", "id": "t2", "name": "Read", "input": {"path": "a"}},
    ]

    assert json.loads(parse_event(assistant_row(blocks)).tool_input) == [
        {"name": "Bash", "input": {"command": "ls"}},
        {"name": "Read", "input": {"path": "a"}},
    ]
    assert parse_event(assistant_row([{"type": "text", "text": "hi"}])).tool_input is None
