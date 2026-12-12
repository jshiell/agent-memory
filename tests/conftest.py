import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from agent_memory.store import open_db  # noqa: E402


@pytest.fixture
def projects(tmp_path):
    return tmp_path / "projects"


@pytest.fixture
def db(tmp_path):
    return open_db(tmp_path / "index.db")
