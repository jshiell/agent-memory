import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters, stdio_client

from agent_memory.cli import default_opencode_db, main
from opencode_db import FakeOpenCode
from transcripts import row, write_lines


def test_ingest_command_builds_the_index_and_prints_counts(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_MEMORY_DB", str(tmp_path / "data" / "index.db"))
    write_lines(
        tmp_path / ".claude" / "projects" / "-work-a" / "s1.jsonl",
        row("user", "u1", "hello"),
        row("assistant", "a1", "hi"),
    )

    main(["ingest"])

    assert "1 sessions, 2 events" in capsys.readouterr().out
    assert (tmp_path / "data" / "index.db").exists()


def test_database_defaults_to_the_user_data_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AGENT_MEMORY_DB", raising=False)
    (tmp_path / ".claude" / "projects").mkdir(parents=True)

    main(["ingest"])

    assert (tmp_path / ".local" / "share" / "agent-memory" / "index.db").exists()


def test_server_mode_keeps_stdout_clean_for_the_protocol(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "AGENT_MEMORY_DB": str(tmp_path / "index.db")}
    (tmp_path / ".claude" / "projects").mkdir(parents=True)

    result = subprocess.run(
        [sys.executable, "-c", "from agent_memory.cli import main; main([])"],
        stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=30,
    )

    assert result.stdout == b""
    assert result.returncode == 0


def test_ingest_command_reports_skipped_lines_and_unreadable_files(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_MEMORY_DB", str(tmp_path / "index.db"))
    project = tmp_path / ".claude" / "projects" / "-work-a"
    write_lines(project / "s1.jsonl", row("user", "u1", "hello"))

    main(["ingest"])
    assert capsys.readouterr().out == "Indexed 1 sessions, 1 events\n"

    write_lines(project / "s2.jsonl", '["user"]')
    write_lines(project / "s3.jsonl", row("user", "u3", "locked"))
    (project / "s3.jsonl").chmod(0)

    main(["ingest"])

    output = capsys.readouterr().out
    assert "Skipped lines kept for later: 1" in output
    assert "Files that could not be read: 1" in output


@pytest.mark.parametrize("environment, expected", [
    ({}, "/home/me/.local/share/opencode/opencode.db"),
    ({"XDG_DATA_HOME": "/data"}, "/data/opencode/opencode.db"),
    ({"XDG_DATA_HOME": ""}, "/home/me/.local/share/opencode/opencode.db"),
    ({"OPENCODE_DB": "opencode-local.db"}, "/home/me/.local/share/opencode/opencode-local.db"),
    ({"OPENCODE_DB": "/elsewhere/my.db", "XDG_DATA_HOME": "/data"}, "/elsewhere/my.db"),
    ({"OPENCODE_DB": ""}, "/home/me/.local/share/opencode/opencode.db"),
    ({"OPENCODE_DB": ":memory:"}, None),
])
def test_opencode_database_is_found_where_opencode_puts_it(monkeypatch, environment, expected):
    monkeypatch.setenv("HOME", "/home/me")
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    assert default_opencode_db() == (expected and Path(expected))


def test_ingest_command_covers_opencode(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_MEMORY_DB", str(tmp_path / "index.db"))
    write_lines(tmp_path / ".claude" / "projects" / "-work-a" / "s1.jsonl", row("user", "u1", "hello"))
    opencode = FakeOpenCode(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    opencode.session()
    opencode.user("msg_1", "hello")

    main(["ingest"])

    assert capsys.readouterr().out == "Indexed 2 sessions, 2 events\n"


def test_ingest_command_works_when_opencode_keeps_its_data_in_memory(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_MEMORY_DB", str(tmp_path / "index.db"))
    monkeypatch.setenv("OPENCODE_DB", ":memory:")

    main(["ingest"])

    assert capsys.readouterr().out == "Indexed 0 sessions, 0 events\n"


def test_the_server_started_from_the_command_line_covers_opencode(tmp_path, monkeypatch):
    """Speaks the protocol to a real server process."""
    write_lines(tmp_path / ".claude" / "projects" / "-work-a" / "s1.jsonl", row("user", "u1", "hello"))
    opencode = FakeOpenCode(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    opencode.session()
    opencode.user("msg_1", "hello")
    env = {**os.environ, "HOME": str(tmp_path), "AGENT_MEMORY_DB": str(tmp_path / "index.db")}
    server = StdioServerParameters(
        command=sys.executable, args=["-c", "from agent_memory.cli import main; main([])"], env=env,
    )

    async def list_sessions():
        async with Client(stdio_client(server)) as client:
            return await client.call_tool("sessions_list", {})

    sessions = asyncio.run(list_sessions()).structured_content["result"]
    assert {session["source"] for session in sessions} == {"claude-code", "opencode"}
