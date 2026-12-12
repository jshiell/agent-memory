from dataclasses import dataclass

CONVERSATION_TYPES = ("user", "assistant")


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


def parse_event(row: dict) -> Event | None:
    row_type = row.get("type")
    if row_type not in CONVERSATION_TYPES:
        return None
    message = row.get("message") or {}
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
        tool_name=None,
        text=_text_of(message.get("content")),
    )


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(
        block.get("text", "") for block in content or [] if block.get("type") == "text"
    )
