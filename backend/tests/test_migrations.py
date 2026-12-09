"""Migrations are the only way the schema changes, on every database we run against.

The API container runs `alembic upgrade head` on every start, so more than one process can
start migrating the same database at once (a redeploy overlapping a restart, or the API and a
second instance). On a shared hosted database that must be safe, and the models must never
drift from the migrations."""

import os
import subprocess
import sys

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text

from app.db.models import Base
from app.db.session import get_engine
from tests.conftest import BACKEND_DIR, alembic_config


def _reset_schema() -> None:
    with get_engine().begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))


def _current_revision() -> list[str]:
    with get_engine().connect() as conn:
        return [r for (r,) in conn.execute(text("SELECT version_num FROM alembic_version"))]


def _head() -> str:
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def test_models_match_migrations():
    with get_engine().connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        diff = compare_metadata(context, Base.metadata)
    assert diff == [], f"models and migrations differ; add a migration: {diff}"


def test_concurrent_upgrades_wait_for_each_other():
    _reset_schema()
    env = {**os.environ, "DATABASE_URL": os.environ["DATABASE_URL"]}
    runs = [
        subprocess.Popen(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND_DIR,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for _ in range(3)
    ]
    results = [(run.wait(timeout=120), run.stdout.read()) for run in runs]
    failed = [output for code, output in results if code != 0]
    assert failed == [], failed[0][-2000:] if failed else ""
    assert _current_revision() == [_head()]
