import hashlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from agent_memory.parse import parse_custom_title, parse_event, parse_title
from agent_memory.store import (
    add_file, insert_event, keep_skipped_line, set_custom_title, set_events_aside, set_title,
)

INTERESTING_MARKERS = (b'"user"', b'"assistant"', b'"ai-title"', b'"custom-title"')
FINGERPRINT_BYTES = 4096
OWN_TOOL_PREFIX = "mcp__agent-memory__"
# What a line of unexpected shape can raise. Other SQLite errors (locked, disk full) are not the
# line's fault, so they must stop the ingest rather than skip good data.
BAD_LINE_ERRORS = (
    ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError,
    sqlite3.IntegrityError, sqlite3.ProgrammingError,
)


@dataclass(frozen=True)
class IngestResult:
    partial: bool  # True when the time budget ran out with files still to ingest
    unreadable_files: int = 0  # files that exist but could not be read; retried on the next call


def ingest(root, conn, budget_seconds: float | None = None) -> IngestResult:
    """Ingest new transcript bytes. The budget is checked between files that had new content,
    so every call makes progress and repeated calls converge. The newest files come first."""
    root = Path(root)
    deadline = None if budget_seconds is None else time.monotonic() + budget_seconds
    paths, unreadable = _newest_first(root)
    for index, path in enumerate(paths):
        project, session_id, is_sidechain = classify(path, root)
        try:
            worked = _ingest_file(conn, path, project, session_id, is_sidechain)
        except OSError as error:
            conn.rollback()
            unreadable += _still_exists(error)
            continue
        out_of_time = deadline is not None and time.monotonic() >= deadline
        if worked and out_of_time and index + 1 < len(paths):
            return IngestResult(partial=True, unreadable_files=unreadable)
    return IngestResult(partial=False, unreadable_files=unreadable)


def _newest_first(root: Path) -> tuple[list[Path], int]:
    """Transcripts by modification time, and how many exist but could not be inspected."""
    modified = {}
    unreadable = 0
    for path in root.rglob("*.jsonl"):
        try:
            modified[path] = path.stat().st_mtime
        except OSError as error:
            unreadable += _still_exists(error)
    return sorted(modified, key=lambda path: (-modified[path], path)), unreadable


def _still_exists(error: OSError) -> bool:
    """False for a file deleted since it was listed, which is normal and needs no report."""
    return not isinstance(error, FileNotFoundError)


def classify(path: Path, root: Path) -> tuple[str, str, bool]:
    parts = path.relative_to(root).parts
    project = parts[0]
    if len(parts) >= 4 and parts[2] == "subagents":
        return project, parts[1], True
    return project, path.stem, False


def _ingest_file(conn, path, project, session_id, is_sidechain) -> bool:
    """Ingest one file; True when it had new content."""
    conn.execute("begin immediate")
    file_id = add_file(conn, path, project, session_id, is_sidechain)
    # One handle throughout, so a file replaced part-way cannot mix two versions.
    with open(path, "rb") as handle:
        start = _resume_position(conn, file_id, handle)
        offset = start
        handle.seek(offset)
        for raw in handle:
            if not raw.endswith(b"\n"):
                break
            _ingest_line(conn, file_id, offset, raw)
            offset += len(raw)
        inode, head_hash, tail_hash = _fingerprint(handle, offset)
    conn.execute(
        "update files set ingested_to = ?, inode = ?, head_hash = ?, tail_hash = ? where id = ?",
        (offset, inode, head_hash, tail_hash, file_id),
    )
    conn.commit()
    return offset != start


def _resume_position(conn, file_id, handle) -> int:
    """Where to continue reading: 0 for a new file or one rewritten since the last ingest."""
    ingested_to, *stored = conn.execute(
        "select ingested_to, inode, head_hash, tail_hash from files where id = ?", (file_id,)
    ).fetchone()
    if ingested_to and _was_rewritten(handle, ingested_to, *stored):
        set_events_aside(conn, file_id, ingested_to)
        return 0
    return ingested_to


def _was_rewritten(handle, ingested_to: int, inode: int, head_hash: str, tail_hash: str) -> bool:
    if os.fstat(handle.fileno()).st_size < ingested_to:
        return True
    current_inode, current_head, current_tail = _fingerprint(handle, ingested_to)
    tail_changed = tail_hash != "" and current_tail != tail_hash  # empty in rows migrated from version 1
    return current_inode != inode or current_head != head_hash or tail_changed


def _fingerprint(handle, end: int) -> tuple[int, str, str]:
    """Inode plus hashes of the first and last few KB of the part of the file before `end`."""
    size = min(FINGERPRINT_BYTES, end)
    return os.fstat(handle.fileno()).st_ino, _hash_at(handle, 0, size), _hash_at(handle, end - size, size)


def _hash_at(handle, start: int, size: int) -> str:
    handle.seek(start)
    return hashlib.sha256(handle.read(size)).hexdigest()


def _ingest_line(conn, file_id, offset, raw: bytes) -> None:
    if not any(marker in raw for marker in INTERESTING_MARKERS):
        return
    conn.execute("savepoint line")
    try:
        _store_line(conn, file_id, offset, raw)
    except BAD_LINE_ERRORS as error:
        conn.execute("rollback to line")
        keep_skipped_line(conn, file_id, offset, f"{type(error).__name__}: {error}", raw)
    conn.execute("release line")


def _store_line(conn, file_id, offset, raw: bytes) -> None:
    data = json.loads(raw)
    title = parse_title(data)
    custom_title = parse_custom_title(data)
    event = parse_event(data)
    if title is not None:
        set_title(conn, file_id, title)
    if custom_title is not None:
        set_custom_title(conn, file_id, custom_title)
    if event is None or _is_own_tool_traffic(conn, event):
        return
    insert_event(conn, file_id, offset, event)


def _is_own_tool_traffic(conn, event) -> bool:
    """Skip this server's tool calls and their results, so searching never re-indexes its own hits."""
    own_ids = [tool_id for tool_id, name in event.tool_calls if name.startswith(OWN_TOOL_PREFIX)]
    for tool_id in own_ids:
        conn.execute("insert or ignore into own_tool_calls(tool_use_id) values (?)", (tool_id,))
    return bool(own_ids) or any(_answers_own_call(conn, tool_id) for tool_id in event.result_ids)


def _answers_own_call(conn, tool_id) -> bool:
    return conn.execute("select 1 from own_tool_calls where tool_use_id = ?", (tool_id,)).fetchone() is not None
