"""Builders for fake Claude Code transcript lines and files."""

import json

TS = "2026-12-12T18:37:27.886Z"


def row(row_type, uuid, text="", timestamp=TS, **extra):
    data = {
        "type": row_type,
        "uuid": uuid,
        "timestamp": timestamp,
        "message": {"role": row_type, "content": text},
    }
    data.update(extra)
    return json.dumps(data)


def tool_use_row(uuid, tool_id, name):
    block = {"type": "tool_use", "id": tool_id, "name": name, "input": {"query": "q"}}
    return json.dumps({"type": "assistant", "uuid": uuid, "message": {"role": "assistant", "content": [block]}})


def tool_result_row(uuid, tool_id, text):
    block = {"type": "tool_result", "tool_use_id": tool_id, "content": text}
    return json.dumps({"type": "user", "uuid": uuid, "message": {"role": "user", "content": [block]}})


def ai_title_row(title):
    return json.dumps({"type": "ai-title", "aiTitle": title, "sessionId": "x"})


def write_lines(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines))


def custom_title_row(title):
    return json.dumps({"type": "custom-title", "customTitle": title, "sessionId": "x"})
