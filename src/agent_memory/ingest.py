import json
from pathlib import Path

from agent_memory.parse import parse_event
from agent_memory.store import add_file, insert_event

CONVERSATION_MARKERS = (b'"user"', b'"assistant"')


def ingest(root, conn) -> None:
    root = Path(root)
    for path in sorted(root.rglob("*.jsonl")):
        project, session_id, is_sidechain = classify(path, root)
        _ingest_file(conn, path, project, session_id, is_sidechain)


def classify(path: Path, root: Path) -> tuple[str, str, bool]:
    parts = path.relative_to(root).parts
    project = parts[0]
    if len(parts) >= 4 and parts[2] == "subagents":
        return project, parts[1], True
    return project, path.stem, False


def _ingest_file(conn, path, project, session_id, is_sidechain) -> None:
    conn.execute("begin immediate")
    file_id = add_file(conn, path, project, session_id, is_sidechain)
    offset = conn.execute("select offset from files where id = ?", (file_id,)).fetchone()[0]
    with open(path, "rb") as handle:
        handle.seek(offset)
        for raw in handle:
            if not raw.endswith(b"\n"):
                break
            _ingest_line(conn, file_id, offset, raw)
            offset += len(raw)
    conn.execute("update files set offset = ? where id = ?", (offset, file_id))
    conn.commit()


def _ingest_line(conn, file_id, offset, raw: bytes) -> None:
    if not any(marker in raw for marker in CONVERSATION_MARKERS):
        return
    try:
        event = parse_event(json.loads(raw))
    except (ValueError, KeyError):
        return
    if event is not None:
        insert_event(conn, file_id, offset, event)
