"""Hosted Postgres (Supabase) publishes tables through a Data API that the public anon key can
reach. The backend never uses it, so every table keeps row level security on, and the Supabase
API roles hold no grants on the schema."""

from alembic import command
from sqlalchemy import text

from app.db.session import get_engine
from tests.conftest import alembic_config

GRANTS_TO_ANON = (
    "GRANT SELECT, INSERT ON organizations TO anon; "
    "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO anon"
)


def test_every_table_has_row_level_security():
    with get_engine().connect() as conn:
        open_tables = (
            conn.execute(
                text(
                    "SELECT c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p') "
                    "AND NOT c.relrowsecurity ORDER BY 1"
                )
            )
            .scalars()
            .all()
        )
    assert open_tables == [], (
        "enable row level security in the migration that creates these tables: "
        'op.execute("ALTER TABLE <name> ENABLE ROW LEVEL SECURITY")'
    )


def test_the_app_role_still_reads_and_writes_with_rls_on(client):
    # The app connects as the tables' owner, which row level security does not restrict.
    res = client.get("/healthz")
    assert res.status_code == 200
    with get_engine().begin() as conn:
        conn.execute(text("INSERT INTO seen_auth_events (event_id, seen_at) VALUES ('x', now())"))
        assert conn.execute(text("SELECT count(*) FROM seen_auth_events")).scalar() == 1


def test_lockdown_revokes_supabase_api_role_grants():
    with get_engine().connect() as conn:
        had_anon = conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = 'anon'")).first()
    command.downgrade(alembic_config(), "0011")
    try:
        with get_engine().begin() as conn:
            if not had_anon:
                # Membership lets a non-superuser (like Supabase's postgres) drop it afterwards.
                conn.execute(text("CREATE ROLE anon NOLOGIN; GRANT anon TO CURRENT_USER"))
            conn.execute(text(GRANTS_TO_ANON))
            assert conn.execute(
                text("SELECT has_table_privilege('anon', 'organizations', 'SELECT')")
            ).scalar()

        command.upgrade(alembic_config(), "head")

        with get_engine().connect() as conn:
            privileges = conn.execute(
                text(
                    "SELECT has_table_privilege('anon', 'organizations', 'SELECT'), "
                    "has_table_privilege('anon', 'organizations', 'INSERT')"
                )
            ).one()
            default_grants = conn.execute(
                text(
                    "SELECT count(*) FROM pg_default_acl d, aclexplode(d.defaclacl) a "
                    "WHERE a.grantee = 'anon'::regrole"
                )
            ).scalar()
        assert tuple(privileges) == (False, False)
        assert default_grants == 0
    finally:
        command.upgrade(alembic_config(), "head")
        if not had_anon:
            with get_engine().begin() as conn:
                conn.execute(text("DROP OWNED BY anon; DROP ROLE anon"))


def test_rls_hides_rows_from_a_role_that_regains_a_grant(client):
    # A later grant by mistake (or a dashboard click) must still expose no rows.
    with get_engine().begin() as conn:
        conn.execute(text("INSERT INTO seen_auth_events (event_id, seen_at) VALUES ('y', now())"))
        conn.execute(
            text(
                "DROP ROLE IF EXISTS rls_probe; CREATE ROLE rls_probe NOLOGIN; "
                "GRANT rls_probe TO CURRENT_USER"
            )
        )
    try:
        with get_engine().begin() as conn:
            # Supabase's API roles have USAGE on the schema, so the probe gets it too.
            conn.execute(text("GRANT USAGE ON SCHEMA public TO rls_probe"))
            conn.execute(text("GRANT SELECT ON seen_auth_events TO rls_probe"))
            conn.execute(text("SET LOCAL ROLE rls_probe"))
            visible = conn.execute(text("SELECT count(*) FROM seen_auth_events")).scalar()
        assert visible == 0
    finally:
        with get_engine().begin() as conn:
            conn.execute(text("DROP OWNED BY rls_probe; DROP ROLE rls_probe"))
