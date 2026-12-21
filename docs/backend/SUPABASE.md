# Supabase Postgres

Resilience uses Supabase only as a managed PostgreSQL database behind the FastAPI backend. Nostr
identity, signing, relays and events are unchanged, the web client keeps calling FastAPI, and no
Supabase client library, Auth, Storage or Data API is used. The backend connects with SQLAlchemy
exactly as it does to the local Docker database.

Why: the free Render database in the old `render.yaml` is deleted 30 days after it is created.
A free Supabase project keeps its data, although Supabase may pause it after 7 days of low
activity (restore it from the dashboard) and free projects have no downloadable backups. Use this project
for staging and demos with fictional data only.

## What the code does for a hosted database

| Protection | Where |
|---|---|
| Concurrent `alembic upgrade head` runs queue on an advisory lock instead of racing | `migrations/env.py` |
| Row level security on every table, no policies; the app's role owns the tables, so it is not restricted | migration `0012` |
| `anon`, `authenticated` and `service_role` lose their grants and default grants on the schema | migration `0012` |
| A Supabase `DATABASE_URL` must use TLS (`sslmode=require`) and must not use port 6543 | `app/settings.py` |
| Pool size per process is configurable (`DATABASE_POOL_SIZE`, `DATABASE_MAX_OVERFLOW`) | `app/settings.py` |
| Settings errors never print the value, so a bad URL can't leak the password into logs | `app/settings.py` |
| Production refuses the documented `dev-only-...` keys | `app/settings.py` |
| `make check-db` verifies all of the above against a live database, read-only | `scripts/check_database.py` |

Every new migration that creates a table must also run
`op.execute("ALTER TABLE <name> ENABLE ROW LEVEL SECURITY")`. `tests/test_data_api_lockdown.py`
fails otherwise.

## 1. Create the project

1. Create the project in a Supabase organization owned by the Resilience team, not in a personal
   account. Members with access should turn on MFA.
2. Name it `resilience-staging`. Choose the region **Central EU (Frankfurt), eu-central-1**: the
   API runs in Render's Frankfurt region, and every request makes several database round trips.
3. Generate the database password in the dashboard. A letters-and-digits password avoids URL
   encoding; otherwise percent-encode it in the connection string. Store it in the team's
   password manager. Never commit it.
4. **Database settings → SSL Configuration:** turn on **Enforce SSL on incoming connections**.
5. **Integrations → Data API:** turn **Enable Data API** off. Resilience never uses it. If someone
   needs it on later, first turn off **Automatically expose new tables** in its settings.
6. Optional: **Database settings → Network restrictions** can limit connections to Render's
   outbound IP addresses for the Frankfurt region (listed on the service's **Connect** menu in
   Render).

## 2. Build the connection string

In the project, open **Connect** and choose **Session pooler**. Render's free services connect over
IPv4, and Supabase's direct connection is IPv6-only without the paid IPv4 add-on. Do not use the
transaction pooler on port 6543: the backend keeps its own pool and psycopg prepares repeated
statements, which transaction mode breaks, so the settings refuse it.

Supabase shows:

```text
postgresql://postgres.<project-ref>:[YOUR-PASSWORD]@aws-1-eu-central-1.pooler.supabase.com:5432/postgres
```

`DATABASE_URL` for Resilience (the `+psycopg` driver and `sslmode=require` added):

```text
postgresql+psycopg://postgres.<project-ref>:<password>@aws-1-eu-central-1.pooler.supabase.com:5432/postgres?sslmode=require
```

Copy the host from the dashboard; the `aws-0` or `aws-1` prefix differs between projects.

## 3. Migrate and check

From `backend/`, with the URL in a local file that is never committed (`.gitignore` covers every
`.env.*` file except the two examples):

```bash
printf 'DATABASE_URL=%s\n' '<the DATABASE_URL above>' > .env.supabase
set -a; . ./.env.supabase; set +a
.venv/bin/alembic upgrade head
SUPABASE_URL=https://<project-ref>.supabase.co SUPABASE_ANON_KEY=<anon key> \
  .venv/bin/python scripts/check_database.py --require-tls
```

The API also runs `alembic upgrade head` on every start, so this step is optional before the first
deploy, but the check is not. Every line must be `PASS` (or `INFO` and `SKIP`):

```text
PASS  TLS           the connection is encrypted
PASS  Migrations    at 0012 (head)
PASS  Row security  on for all 24 tables
PASS  API roles     anon, authenticated, service_role have no access to the app schema
PASS  App access    postgres owns every table
INFO  Pool          each process may open up to 6 connections (DATABASE_POOL_SIZE 4 + DATABASE_MAX_OVERFLOW 2)
PASS  Data API      returned no data to the anon key (HTTP <status>)
```

`App access` may instead say the role bypasses row security; both are a pass. The Data API line
shows whatever status Supabase returns with the API turned off; anything except rows is a pass.

Never run `pytest` with `TEST_DATABASE_URL` pointing at Supabase: the test fixture drops and
recreates the `public` schema.

## 4. Point the Render API at Supabase

1. In Render, open the `resilience-api` service, **Environment**, and set `DATABASE_URL` to the
   value from step 2. Render ignores `sync: false` variables when it updates an existing
   Blueprint, so this is always a manual step.
2. Sync the Blueprint (or let auto-sync run after the merge). It adds `DATABASE_POOL_SIZE`,
   `DATABASE_MAX_OVERFLOW`, and generated `MEMBERSHIP_BOX_KEY` and `NWC_STORAGE_KEY`. The API
   refuses to start in production without real values for those two keys.
3. Deploy. The container runs `alembic upgrade head`, then starts uvicorn.
4. Check `https://<service>.onrender.com/healthz` returns `{"status":"ok"}` and `/v1/config`
   returns the signed event.
5. Run `scripts/check_database.py` again from your computer, then smoke-test the flows in
   `RUNBOOK.md` with fictional data: approve an organization, enroll a counsellor, create a
   group and a private circle, and run a signet donation.

### Connection budget

On the free plan Supabase's pooler holds at most 15 Postgres connections for the `postgres` role,
and in session mode each open client connection keeps one. Keep the sum of
`DATABASE_POOL_SIZE + DATABASE_MAX_OVERFLOW` over every process below that, with room for the
dashboard and migrations:

| Process | Pool + overflow | Running on Render free today |
|---|---|---|
| API, with the worker's jobs in a thread (`RUN_WORKER_IN_API`) | 4 + 2 = 6 | yes |
| Worker as its own process | 4 + 2 = 6 | no (paid only; not needed while the API runs the jobs) |
| relay-policy | 2 + 1 = 3 | no (staging uses hosted public relays) |
| Total | 15 | 6 |

If a separate worker or relay-policy joins, lower their pools or raise the pool size under
**Database settings → Connection pooling** on a paid compute size.

## 5. Cut over and retire the Render database

1. Find out whether `resilience-db` still exists in the Render dashboard. A free database created
   on 3 October 2026 expired 30 days later.
2. If it exists and holds data worth keeping, note that its rows sealed with the old development
   keys can't be opened once `MEMBERSHIP_BOX_KEY` and `NWC_STORAGE_KEY` change: `member_box` in
   `support_group_memberships`, `support_group_join_requests` and `private_circle_members`, and
   `encrypted_client_secret` in `organization_wallet_connections`. For staging data the
   recommendation is to start fresh. Otherwise copy the data only, after migrating Supabase, with
   PostgreSQL 17 client tools:

   ```bash
   pg_dump --data-only --no-owner --no-privileges --exclude-table=alembic_version \
     "$RENDER_EXTERNAL_DATABASE_URL" > render-data.sql
   psql "$SUPABASE_SESSION_POOLER_URL" --single-transaction -v ON_ERROR_STOP=1 -f render-data.sql
   ```

   Then reconnect each organization's wallet, have members rejoin groups and circles, and delete
   `render-data.sql`.
3. When the API has run on Supabase for a few days, delete `resilience-db` in the Render dashboard.
   Removing it from `render.yaml` does not delete it.

Rollback: set `DATABASE_URL` back to the Render database's internal URL while it still exists.
Migration `0012` is harmless there.
