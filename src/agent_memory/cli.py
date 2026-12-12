"""Console entry point: `agent-memory` serves MCP over stdio; `agent-memory ingest` builds the index."""

import os
import sys
from pathlib import Path

from agent_memory.ingest import ingest
from agent_memory.server import build_server
from agent_memory.store import open_db


def default_db_path() -> Path:
    override = os.environ.get("AGENT_MEMORY_DB")
    return Path(override) if override else Path.home() / ".local" / "share" / "agent-memory" / "index.db"


def default_projects_root() -> Path:
    return Path.home() / ".claude" / "projects"


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if args == ["ingest"]:
        _ingest_everything()
    elif not args:
        build_server(default_db_path(), default_projects_root()).run()
    else:
        sys.exit("usage: agent-memory [ingest]")


def _ingest_everything() -> None:
    conn = open_db(default_db_path())
    try:
        ingest(default_projects_root(), conn)
        sessions = conn.execute("select count(distinct project || '/' || session_id) from files").fetchone()[0]
        events = conn.execute("select count(*) from events").fetchone()[0]
    finally:
        conn.close()
    print(f"Indexed {sessions} sessions, {events} events")


if __name__ == "__main__":
    main()
