import os

import pytest

#: Order matters — children before parents, since TRUNCATE is not deferred.
_TABLES = (
    "drills",
    "mastery",
    "element_edges",
    "elements",
    "sessions",
    "topics",
    "concepts",
    "schema_version",
)


@pytest.fixture(autouse=True)
def isolated_learn_home(tmp_path, monkeypatch):
    """Give every test a clean store.

    On SQLite that's free: point LEARN_HOME at a fresh tmp_path and each test
    gets its own file. Postgres has no equivalent — every test shares one
    database — so the tables are emptied instead. Without this the suite passes
    on SQLite and fails on Postgres for reasons that look like real bugs.
    """
    monkeypatch.setenv("LEARN_HOME", str(tmp_path / "learn"))

    if os.environ.get("LEARN_DB_URL"):
        _truncate_all()

    yield


def _truncate_all():
    from learning_mcp import db

    with db.connect() as conn:
        conn.execute(
            f"TRUNCATE {', '.join(_TABLES)} RESTART IDENTITY CASCADE"
        )
