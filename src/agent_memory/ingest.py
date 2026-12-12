import hashlib
import json
import os
from pathlib import Path

from agent_memory.parse import parse_event
from agent_memory.store import add_file, insert_event

CONVERSATION_MARKERS = (b'"user"', b'"assistant"')
HEAD_BYTES = 4096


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
    offset, inode, head_hash = conn.execute(
        "select offset, inode, head_hash from files where id = ?", (file_id,)
    ).fetchone()
    if offset and _was_rewritten(path, offset, inode, head_hash):
        conn.execute("delete from events where file_id = ?", (file_id,))
        offset = 0
    with open(path, "rb") as handle:
        handle.seek(offset)
        for raw in handle:
            if not raw.endswith(b"\n"):
                break
            _ingest_line(conn, file_id, offset, raw)
            offset += len(raw)
    conn.execute(
        "update files set offset = ?, inode = ?, head_hash = ? where id = ?",
        (offset, os.stat(path).st_ino, _head_hash(path, offset), file_id),
    )
    conn.commit()


def _head_hash(path, offset: int) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read(min(HEAD_BYTES, offset))).hexdigest()


def _was_rewritten(path, offset: int, inode: int, head_hash: str) -> bool:
    stat = os.stat(path)
    return (
        stat.st_size < offset
        or stat.st_ino != inode
        or _head_hash(path, offset) != head_hash
    )


def _ingest_line(conn, file_id, offset, raw: bytes) -> None:
    if not any(marker in raw for marker in CONVERSATION_MARKERS):
        return
    try:
        event = parse_event(json.loads(raw))
    except (ValueError, KeyError):
        return
    if event is not None:
        insert_event(conn, file_id, offset, event)
