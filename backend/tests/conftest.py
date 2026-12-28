"""Shared test setup: an isolated database for the whole suite.

The smoke tests import the real app object, so without this they would write to
the local mh_ai.db. Daily quota counters live in that file, and after enough
runs on the same day the routes start answering 429/503 instead of the thing
each test is actually checking. One throwaway database per run keeps the suite
deterministic and leaves the developer's own data alone.
"""

import os
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mh-ai-tests-"))
os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP / 'tests.db').as_posix()}"
os.environ.setdefault("APP_ENV", "test")
# Run agent tasks inside the request: SQLite has a single writer, so a
# background thread and a request would collide even though Postgres would not.
os.environ.setdefault("MH_TASKS_INLINE", "1")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def pytest_sessionstart(session):
    """Create the schema once in the throwaway database before any test runs."""
    from app.db import get_engine, init_db

    init_db(get_engine())
