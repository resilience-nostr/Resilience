"""Checks that the database in DATABASE_URL is ready and safe to run Resilience on.

Run it after provisioning a hosted database such as Supabase, and after any change to the
database settings:

    .venv/bin/python scripts/check_database.py            # reads DATABASE_URL from .env
    make ENV_FILE=.env.staging check-db

Set SUPABASE_URL (https://<ref>.supabase.co) and SUPABASE_ANON_KEY to also probe the project's
Data API from outside, the way anyone holding the public key could. Read-only: it never writes.
Exits 1 when a check fails. See docs/backend/SUPABASE.md.
"""

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text
from sqlalchemy.engine import make_url

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.db.session import make_engine  # noqa: E402
from app.settings import SUPABASE_HOST_SUFFIXES, get_settings  # noqa: E402

# The roles Supabase's Data API (PostgREST) and GraphQL endpoint act as.
HOSTED_API_ROLES = ("anon", "authenticated", "service_role")
LOCAL_HOSTS = {None, "", "localhost", "127.0.0.1", "::1"}
TABLES = (
    "SELECT c.oid, c.relname, c.relrowsecurity, c.relowner FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p') ORDER BY c.relname"
)


def _names(names: list[str]) -> str:
    """A short list for one output line: the first three names and a count of the rest."""
    if len(names) <= 4:
        return ", ".join(names)
    return f"{', '.join(names[:3])} and {len(names) - 3} more"


@dataclass
class Check:
    status: str  # PASS, FAIL, INFO or SKIP
    name: str
    detail: str


def tls_check(host: str | None, ssl_in_use: bool, require: bool = False) -> Check:
    if ssl_in_use:
        return Check("PASS", "TLS", "the connection is encrypted")
    hosted = (host or "").lower().endswith(SUPABASE_HOST_SUFFIXES)
    if hosted or require:
        return Check("FAIL", "TLS", "the connection is not encrypted; add ?sslmode=require")
    if host in LOCAL_HOSTS:
        return Check("PASS", "TLS", "local connection")
    return Check("INFO", "TLS", f"not encrypted; acceptable only on a private network ({host})")


def migrations_check(conn: Connection) -> Check:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    head = ScriptDirectory.from_config(config).get_current_head()
    exists = conn.execute(text("SELECT to_regclass('alembic_version') IS NOT NULL")).scalar()
    current = (
        conn.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
        if exists
        else []
    )
    if current == [head]:
        return Check("PASS", "Migrations", f"at {head} (head)")
    found = ", ".join(current) or "none"
    return Check("FAIL", "Migrations", f"at {found}, expected {head}; run alembic upgrade head")


def row_security_check(conn: Connection) -> Check:
    tables = conn.execute(text(TABLES)).all()
    if not tables:
        return Check("FAIL", "Row security", "no tables found; run alembic upgrade head")
    open_tables = [t.relname for t in tables if not t.relrowsecurity]
    if open_tables:
        return Check("FAIL", "Row security", "off for " + _names(open_tables))
    return Check("PASS", "Row security", f"on for all {len(tables)} tables")


def api_roles_check(conn: Connection, roles: tuple[str, ...] = HOSTED_API_ROLES) -> Check:
    present = (
        conn.execute(
            text("SELECT rolname FROM pg_roles WHERE rolname = ANY(:roles) ORDER BY 1"),
            {"roles": list(roles)},
        )
        .scalars()
        .all()
    )
    if not present:
        return Check("PASS", "API roles", "no hosted API roles here (plain Postgres)")
    problems = []
    for role in present:
        tables = (
            conn.execute(
                text(
                    "SELECT c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p', 'v', 'm') "
                    "AND has_table_privilege(:role, c.oid, 'SELECT,INSERT,UPDATE,DELETE') "
                    "ORDER BY 1"
                ),
                {"role": role},
            )
            .scalars()
            .all()
        )
        if tables:
            problems.append(f"{role} can read or write {_names(tables)}")
        defaults = conn.execute(
            text(
                "SELECT count(*) FROM pg_default_acl d, aclexplode(d.defaclacl) a "
                "WHERE a.grantee = (SELECT oid FROM pg_roles WHERE rolname = :role) "
                "AND d.defaclrole = (SELECT oid FROM pg_roles WHERE rolname = current_user) "
                "AND d.defaclnamespace IN (0, (SELECT oid FROM pg_namespace "
                "WHERE nspname = current_schema()))"
            ),
            {"role": role},
        ).scalar()
        if defaults:
            problems.append(f"{role} gets access to new tables by default")
    if problems:
        return Check("FAIL", "API roles", "; ".join(problems) + "; run alembic upgrade head")
    return Check("PASS", "API roles", f"{', '.join(present)} have no access to the app schema")


def app_access_check(conn: Connection) -> Check:
    user, bypasses = conn.execute(
        text(
            "SELECT current_user, rolsuper OR rolbypassrls FROM pg_roles "
            "WHERE rolname = current_user"
        )
    ).one()
    if bypasses:
        return Check("PASS", "App access", f"{user} bypasses row security")
    hidden = [
        t.relname
        for t in conn.execute(text(TABLES)).all()
        if t.relrowsecurity
        and not conn.execute(
            text("SELECT pg_has_role(current_user, :owner, 'USAGE')"), {"owner": t.relowner}
        ).scalar()
    ]
    if hidden:
        return Check(
            "FAIL",
            "App access",
            f"{user} neither owns nor bypasses row security on {_names(hidden)}, so the app "
            "would see no rows; connect as the role that ran the migrations",
        )
    return Check("PASS", "App access", f"{user} owns every table")


def database_checks(conn: Connection, host: str | None, ssl_in_use: bool, require_tls=False):
    return [
        tls_check(host, ssl_in_use, require_tls),
        migrations_check(conn),
        row_security_check(conn),
        api_roles_check(conn),
        app_access_check(conn),
    ]


def data_api_check(
    base_url: str | None, anon_key: str | None, client: httpx.Client | None = None
) -> Check:
    if not base_url or not anon_key:
        return Check("SKIP", "Data API", "set SUPABASE_URL and SUPABASE_ANON_KEY to probe it")
    url = base_url.rstrip("/") + "/rest/v1/organizations"
    headers = {"apikey": anon_key, "Authorization": f"Bearer {anon_key}"}
    client = client or httpx.Client(timeout=10)
    try:
        response = client.get(url, params={"select": "id", "limit": "1"}, headers=headers)
    except httpx.HTTPError as error:
        return Check("FAIL", "Data API", f"could not reach {url}: {type(error).__name__}")
    if response.status_code != 200:
        return Check(
            "PASS", "Data API", f"returned no data to the anon key (HTTP {response.status_code})"
        )
    try:
        rows = response.json()
    except ValueError:
        return Check("FAIL", "Data API", "answered HTTP 200 with a non-JSON body; check by hand")
    if rows:
        return Check("FAIL", "Data API", "the anon key can read organizations; turn it off now")
    return Check(
        "FAIL",
        "Data API",
        "the anon key reaches organizations (row security hides the rows); turn the Data API off",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--require-tls", action="store_true", help="fail on an unencrypted link")
    args = parser.parse_args()

    settings = get_settings()
    url = make_url(settings.database_url)
    engine = make_engine(settings.model_copy(update={"database_pool_size": 1}))
    try:
        with engine.connect() as conn:
            version = conn.execute(text("SHOW server_version")).scalar()
            ssl_in_use = bool(conn.connection.dbapi_connection.pgconn.ssl_in_use)
            print(f"Database  {url.host}:{url.port or 5432}/{url.database} as {url.username}")
            print(f"          PostgreSQL {version}")
            checks = database_checks(conn, url.host, ssl_in_use, args.require_tls)
    finally:
        engine.dispose()
    size, overflow = settings.database_pool_size, settings.database_max_overflow
    checks.append(
        Check(
            "INFO",
            "Pool",
            f"each process may open up to {size + overflow} connections "
            f"(DATABASE_POOL_SIZE {size} + DATABASE_MAX_OVERFLOW {overflow})",
        )
    )
    checks.append(
        data_api_check(os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_ANON_KEY"))
    )
    for check in checks:
        print(f"{check.status:<5} {check.name:<13} {check.detail}")
    return 1 if any(c.status == "FAIL" for c in checks) else 0


if __name__ == "__main__":
    sys.exit(main())
