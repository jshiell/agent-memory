import json
import re
from dataclasses import dataclass

CONVERSATION_TYPES = ("user", "assistant")
LONE_SURROGATE = re.compile("[\ud800-\udfff]")  # half an emoji: valid in JSON, not storable as UTF-8


@dataclass(frozen=True)
class Event:
    uuid: str
    parent_uuid: str | None
    message_id: str | None
    role: str
    timestamp: str | None
    cwd: str | None
    git_branch: str | None
    is_sidechain: bool
    is_meta: bool
    tool_name: str | None
    text: str
    tool_calls: tuple[tuple[str, str], ...] = ()  # (tool_use id, tool name)
    tool_input: str | None = None  # the original tool calls as JSON: [{"name", "input"}, ...]
    result_ids: tuple[str, ...] = ()  # tool_use ids this row answers


def parse_event(row: dict) -> Event | None:
    row_type = row.get("type")
    if row_type not in CONVERSATION_TYPES:
        return None
    message = row.get("message") or {}
    content = message.get("content")
    calls = [block for block in _blocks(content) if block.get("type") == "tool_use"]
    return Event(
        uuid=row["uuid"],
        parent_uuid=row.get("parentUuid"),
        message_id=message.get("id"),
        role=row_type,
        timestamp=row.get("timestamp"),
        cwd=row.get("cwd"),
        git_branch=row.get("gitBranch"),
        is_sidechain=bool(row.get("isSidechain")),
        is_meta=bool(row.get("isMeta")),
        tool_name=_tool_name_of(content),
        text=storable(_text_of(content)),
        tool_calls=tuple((call.get("id", ""), call.get("name", "")) for call in calls),
        tool_input=tool_input_json((call.get("name", ""), call.get("input")) for call in calls) if calls else None,
        result_ids=tuple(
            block.get("tool_use_id", "")
            for block in _blocks(content)
            if block.get("type") == "tool_result"
        ),
    )


def parse_title(row: dict) -> str | None:
    if row.get("type") == "ai-title":
        return storable(row.get("aiTitle") or "") or None
    return None


def parse_custom_title(row: dict) -> str | None:
    if row.get("type") == "custom-title":
        return storable(row.get("customTitle") or "") or None
    return None


def storable(text: str) -> str:
    return LONE_SURROGATE.sub("\ufffd", text)


def tool_call_text(name: str, tool_input) -> str:
    """The tool name, then one `key: value` line per value. Values are not escaped, so every word is searchable."""
    return "\n".join([name, *_labelled_values(tool_input)])


def tool_input_json(calls) -> str:
    return json.dumps([{"name": name, "input": tool_input} for name, tool_input in calls])


def _labelled_values(value, key: str = "") -> list[str]:
    if isinstance(value, dict):
        return [line for name, item in value.items() for line in _labelled_values(item, name)]
    if isinstance(value, list):
        return [line for item in value for line in _labelled_values(item, key)]
    text = value if isinstance(value, str) else json.dumps(value)
    return [f"{key}: {text}" if key else text]


def _blocks(content) -> list[dict]:
    return content if isinstance(content, list) else []


def _tool_name_of(content) -> str | None:
    for block in _blocks(content):
        if block.get("type") == "tool_use":
            return block.get("name")
    return None


def _block_text(block: dict) -> str:
    if block.get("type") == "text":
        return block.get("text", "")
    if block.get("type") == "tool_use":
        return tool_call_text(block.get("name", ""), block.get("input"))
    if block.get("type") == "tool_result":
        return _text_of(block.get("content"))
    return ""


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(text for text in map(_block_text, _blocks(content)) if text)
