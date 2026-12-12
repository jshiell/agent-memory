import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from agent_memory.store import open_db  # noqa: E402


@pytest.fixture
def projects(tmp_path):
    return tmp_path / "projects"


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "index.db"


@pytest.fixture
def db(db_path):
    return open_db(db_path)
