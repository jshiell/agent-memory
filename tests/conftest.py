import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from agent_memory.store import open_db  # noqa: E402


@pytest.fixture(autouse=True)
def no_real_sessions(tmp_path_factory, monkeypatch):
    """Keep every test away from the user's own Claude Code and OpenCode data."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("OPENCODE_DB", raising=False)


@pytest.fixture
def projects(tmp_path):
    return tmp_path / "projects"


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "index.db"


@pytest.fixture
def db(db_path):
    return open_db(db_path)
