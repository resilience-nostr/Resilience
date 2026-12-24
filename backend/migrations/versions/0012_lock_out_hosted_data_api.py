"""lock hosted Data APIs out of the app schema

Supabase publishes every table in the exposed schema through its Data API, which anyone holding
the project's public anon key can call, and by default grants its API roles access to each new
table. Resilience never uses that API: only the API, the worker and relay-policy connect, as the
role that runs the migrations and so owns these tables. This migration:

- enables row level security on every table, with no policies. Table owners are not subject to it,
  so the backend is unaffected; any other role without BYPASSRLS sees no rows.
- where Supabase's API roles exist, revokes their grants on this schema and the default grants
  they would get on tables, sequences and functions this role creates later.

On plain Postgres (local, CI, Render) the API roles don't exist and only the first part applies.
Every later migration that creates a table must enable row level security on it; the tests fail
otherwise. Written as one SQL block without % signs so `alembic upgrade --sql` output runs as is.

Revision ID: 0012
Revises: 0011
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# anon, authenticated and service_role are the roles Supabase's Data API and GraphQL act as.
# ALTER DEFAULT PRIVILEGES without FOR ROLE changes the defaults of the migrating role.
UPGRADE = """
DO $$
DECLARE
    app_schema text := current_schema();
    tbl text;
    api_role text;
    kind text;
BEGIN
    FOR tbl IN
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = app_schema AND c.relkind IN ('r', 'p')
    LOOP
        EXECUTE 'ALTER TABLE ' || quote_ident(app_schema) || '.' || quote_ident(tbl)
            || ' ENABLE ROW LEVEL SECURITY';
    END LOOP;

    FOREACH api_role IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
        CONTINUE WHEN NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = api_role);
        FOREACH kind IN ARRAY ARRAY['TABLES', 'SEQUENCES', 'FUNCTIONS'] LOOP
            EXECUTE 'REVOKE ALL ON ALL ' || kind || ' IN SCHEMA ' || quote_ident(app_schema)
                || ' FROM ' || quote_ident(api_role);
            EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA ' || quote_ident(app_schema)
                || ' REVOKE ALL ON ' || kind || ' FROM ' || quote_ident(api_role);
        END LOOP;
    END LOOP;
END
$$;
"""

# The revoked grants are deliberately not restored: re-exposing the tables to the anon key is
# never the safe direction.
DOWNGRADE = """
DO $$
DECLARE
    app_schema text := current_schema();
    tbl text;
BEGIN
    FOR tbl IN
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = app_schema AND c.relkind IN ('r', 'p')
    LOOP
        EXECUTE 'ALTER TABLE ' || quote_ident(app_schema) || '.' || quote_ident(tbl)
            || ' DISABLE ROW LEVEL SECURITY';
    END LOOP;
END
$$;
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
