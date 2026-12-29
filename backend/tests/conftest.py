"""Pytest fixtures for the Smart Shops WSN backend test suite.

Isolation strategy
------------------
backend/app.py resolves its database at import time (from database.DATABASE).
For per-test isolation each test gets a FRESH temporary SQLite file: the
fixture re-points database.DATABASE AND app.DATABASE to the new path and
re-runs create_database() before yielding the Flask test client. No test
ever touches a real wsn.db.
"""

import os
import sys

import pytest

# Smart Logic integration fix (2026-10-21): this file lives in backend/tests/,
# so the backend package directory is TWO levels up, not one. The previous
# single dirname() only worked when pytest was invoked with CWD=backend/ and
# broke root-level invocations (`pytest backend/tests/` from the project root)
# with ModuleNotFoundError: database. Both layouts now work.
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


@pytest.fixture()
def client(tmp_path):
    import database  # noqa: E402  (path set above)

    db_path = str(tmp_path / "test_wsn.db")

    # Re-point both modules to the fresh database. app.py imported DATABASE
    # by value from database, so both names must be updated.
    database.DATABASE = db_path

    import app  # noqa: E402

    app.DATABASE = db_path
    database.create_database()  # create schema in the fresh file

    app.app.config["TESTING"] = True
    with app.app.test_client() as test_client:
        yield test_client


@pytest.fixture()
def db_path(tmp_path):
    """Expose the current test's database path for direct SQLite checks."""
    import database  # noqa: E402

    return database.DATABASE


# ---------------------------------------------------------------------------
# Shared payload builders now live in backend_test_helpers.py under a UNIQUE
# module name (2026-10-22): the plain name `conftest` collided between
# backend/tests and smart_logic/tests when both suites ran in one pytest
# invocation. Fixtures below; builders are imported by tests directly.
# ---------------------------------------------------------------------------
from backend_test_helpers import (  # noqa: E402,F401  (re-exported)
    BASE_EPOCH,
    epoch_now,
    reading_body,
    shop2_all_null_body,
    status_body,
)
