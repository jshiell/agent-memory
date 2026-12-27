"""Bring the index up to date with every tool whose sessions it holds."""

import time

from agent_memory.ingest import IngestResult, ingest
from agent_memory.opencode import ingest_opencode


def ingest_all(conn, projects_root, opencode_db=None, budget_seconds: float | None = None) -> IngestResult:
    """Claude Code first, then OpenCode in the time that is left. While Claude Code is behind, OpenCode waits."""
    started = time.monotonic()
    claude_code = ingest(projects_root, conn, budget_seconds)
    if claude_code.partial or opencode_db is None:
        return claude_code
    left = None if budget_seconds is None else max(0, budget_seconds - (time.monotonic() - started))
    opencode = ingest_opencode(opencode_db, conn, left)
    return IngestResult(opencode.partial, claude_code.unreadable_files + opencode.unreadable_files)
