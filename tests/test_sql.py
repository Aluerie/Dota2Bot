# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Every SQL query in the bot's source has to prepare against a database built from the migrations.

PostgreSQL checks each query's tables, columns, functions and types without running it, so a typo or a missing
table or migration fails here instead of on prod. Queries built with f-strings can't be checked and are listed
in the failure message.

Runs only when ``SQL_CHECK_POSTGRES`` holds a connection string of a user who may create databases: CI sets it,
and at home LalaBot's dev-db container works (``postgresql://postgres:<password>@localhost:5433/postgres``).
"""

import asyncio
import os
from pathlib import Path

import pytest

from shared import sqlcheck

ROOT = Path(__file__).resolve().parents[1]
DSN = os.environ.get("SQL_CHECK_POSTGRES")
# The columns of IreBot's table that `ext.dm` reads, IreBot's migrations own the real one.
# A change to them there doesn't fail this test: keep the stub in step with IreBot's `irenesbot.tokens`.
IREBOT_TABLES = """
    CREATE SCHEMA irenesbot;
    CREATE TABLE irenesbot.tokens (user_id TEXT PRIMARY KEY, display_name TEXT);
"""


@pytest.mark.skipif(DSN is None, reason="SQL_CHECK_POSTGRES is not set")
def test_every_query_prepares() -> None:
    assert DSN is not None
    queries, fstrings = sqlcheck.find_queries(ROOT / "src")
    failures = asyncio.run(
        sqlcheck.prepare_all(
            DSN,
            queries,
            search_path="dota2bot",
            migration_dirs=[("dota2bot", ROOT / "migrations")],
            setup_sql=[IREBOT_TABLES],
        )
    )
    assert queries, "found no queries, so the search for them is broken"
    unchecked = "\n".join(f"  {query.location}" for query in fstrings) or "  (none)"
    report = "\n".join(f"{query.location}: {error}" for query, error in failures)
    assert not failures, f"{report}\n\nNot checked (f-strings):\n{unchecked}"
