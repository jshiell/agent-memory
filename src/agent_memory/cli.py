"""Console entry point: `agent-memory` serves MCP over stdio; `agent-memory ingest` builds the index."""

import os
import sys
from pathlib import Path

from agent_memory.server import build_server
from agent_memory.sources import ingest_all
from agent_memory.store import count_skipped_lines, open_db


def default_db_path() -> Path:
    override = os.environ.get("AGENT_MEMORY_DB")
    return Path(override) if override else Path.home() / ".local" / "share" / "agent-memory" / "index.db"


def default_projects_root() -> Path:
    return Path.home() / ".claude" / "projects"


def default_opencode_db() -> Path | None:
    """OpenCode's own rule for its database path; None when it keeps its data in memory."""
    name = os.environ.get("OPENCODE_DB") or "opencode.db"
    if name == ":memory:":
        return None
    data_home = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(data_home, "opencode", name)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if args == ["ingest"]:
        _ingest_everything()
    elif not args:
        build_server(default_db_path(), default_projects_root(), opencode_db=default_opencode_db()).run()
    else:
        sys.exit("usage: agent-memory [ingest]")


def _ingest_everything() -> None:
    conn = open_db(default_db_path())
    try:
        result = ingest_all(conn, default_projects_root(), default_opencode_db())
        sessions = conn.execute("select count(distinct project || '/' || session_id) from files").fetchone()[0]
        events = conn.execute("select count(*) from events").fetchone()[0]
        skipped = count_skipped_lines(conn)
    finally:
        conn.close()
    print(f"Indexed {sessions} sessions, {events} events")
    if skipped:
        print(f"Skipped lines kept for later: {skipped}")
    if result.unreadable_files:
        print(f"Files that could not be read: {result.unreadable_files}")


if __name__ == "__main__":
    main()
