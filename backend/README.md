# Resilience backend

FastAPI API, PostgreSQL database, background worker, and Nostr relay.

For the complete start-up, API, relay, testing, and troubleshooting guide, see
[`docs/backend/RUNBOOK.md`](../docs/backend/RUNBOOK.md).

## Requirements

- Python 3.11 or newer
- Docker Engine with Docker Compose v2
- `jq` (used by the example commands)

On Ubuntu, install the local tools with:

```bash
sudo apt update
sudo apt install python3-venv jq docker.io docker-compose-v2
sudo usermod -aG docker "$USER"
```

Log out and back in after adding your user to the `docker` group.

## First-time setup

From the repository root:

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
```

Create and sign a development client configuration. This generates a throwaway development key;
never use `--dev` or its generated key in production.

```bash
KEY=$(python scripts/sign_config.py --dev | grep '^PLATFORM_PUBKEY=')
sed -i "s/^PLATFORM_PUBKEY=.*/$KEY/" .env
```

The example already uses PostgreSQL host port `5433` so it can coexist with a PostgreSQL
installation on `5432`. `DATABASE_URL` is for commands run on the host; `DOCKER_DATABASE_URL`
uses the Compose service name `db` and its internal port `5432`.

### Switching environments

Keep one untracked environment file per deployment, for example `.env`, `.env.staging`, and
`.env.production`. Start Compose with the one you want:

```bash
docker compose --env-file .env up --build
docker compose --env-file .env.staging up --build
```

Each file must set `BACKEND_ENV_FILE` to its own filename (for example,
`BACKEND_ENV_FILE=.env.staging`). This makes Compose pass that same file into the API, worker,
and relay-policy containers instead of always loading `.env`.

`CLIENT_RELAY_URLS` is the source for the relay URLs embedded by `scripts/sign_config.py`.
After changing the relay URLs or platform key, sign the client configuration with the matching
file and restart the API:

```bash
python scripts/sign_config.py --env-file .env.staging
```

The frontend receives the new relay list from signed `GET /v1/config`; it does not need relay URLs
of its own. `.env.production.example` documents the deployed values without containing real
secrets.

## Run the full stack

From `backend/`:

```bash
docker compose up --build
```

The same operation is available through the checked-in run commands:

```bash
make up
make ps
make logs
make down
```

Use a different environment profile without editing the Makefile:

```bash
make ENV_FILE=.env.staging up
make ENV_FILE=.env.staging sign-config
```

For local Python debugging, start only PostgreSQL and run the desired process:

```bash
make db
make migrate
make api             # FastAPI with reload
make worker          # in another terminal
make relay-policy    # in another terminal
```

Open the repository root in VS Code to use the equivalent **Backend: FastAPI**, **Backend:
Worker**, **Backend: Relay policy**, and **Backend: Python services** Run and Debug entries. The
tasks menu also contains full-stack start, stop, logs, migration, and code checks. These debug
profiles read `backend/.env`; use the Makefile commands when selecting another env file.

Run the local quality checks with:

```bash
make lint
make format-check
make test
# or all three
make check
```

This starts PostgreSQL, the Nostr relay, the API, and the worker. The API applies database
migrations on startup. Wait until the API container reports healthy. The services are available
locally at:

- API: `http://localhost:8000`
- Relay: `ws://localhost:7777`
- PostgreSQL: `localhost:5433`

Check the API from another terminal:

```bash
curl -fsS http://localhost:8000/healthz
curl -fsS http://localhost:8000/v1/config | jq
```

Stop the stack with `Ctrl+C`, or from another terminal run:

```bash
docker compose down
```

To also delete local database and relay data, run `docker compose down -v`. This permanently
deletes the Compose volumes.

## Run the API with reload

Use this when changing Python code. Keep PostgreSQL in Docker and run the API and worker directly
in terminal sessions. Start the database from `backend/`:

```bash
docker compose up -d db
```

The `.env` file must point to `localhost:5433`, as set above. In the first terminal:

```bash
source .venv/bin/activate
alembic upgrade head
uvicorn app.main:app --reload --no-access-log
```

In a second terminal, from `backend/`:

```bash
source .venv/bin/activate
python -m app.worker
```

The API and worker load `.env` when they start. Restart them after changing `.env`.

To run the relay as well, start the full Compose stack. Stop its `api` and `worker` containers first
if you are running those processes directly:

```bash
docker compose up -d db relay
docker compose stop api worker
```

## Run the checks

Tests require a PostgreSQL database named `resilience_test`. They drop and recreate its `public`
schema, so do not point `TEST_DATABASE_URL` at a database with data you need.

Start the Docker database and create the test database if it does not already exist:

```bash
docker compose up -d db
docker compose exec db psql -U resilience -tc \
  "select 1 from pg_database where datname='resilience_test'" | grep -q 1 \
  || docker compose exec db psql -U resilience -c "create database resilience_test"
```

In the same terminal where you will run pytest:

```bash
source .venv/bin/activate
PORT=$(docker compose port db 5432 | cut -d: -f2)
export TEST_DATABASE_URL="postgresql+psycopg://resilience:resilience@localhost:${PORT}/resilience_test"
ruff check .
ruff format --check .
pytest -v
```

## Test signing helpers

`scripts/nostr_dev.py` provides development-only helpers for creating Nostr test keys, NIP-98
headers, NIP-05 test files, operational-key authorizations/revocations, one-use counselor invites,
signed counsellor rosters, and signed counsellor profiles. Use only throwaway secret keys with this script. Run
`python scripts/nostr_dev.py --help` for usage.

### Organization key hierarchy

The NIP-05 organization identity is the **offline root key**. Keep its secret offline after the
organization applies. It does not sign routine rosters. Instead it signs:

- kind `30382` authorization events for online operational keys, including `p`, `scope`,
  `valid_from`, and NIP-40 `expiration` tags;
- kind `30383` emergency revocations for a compromised operational key.

An authorized operational key with `roster` scope signs the kind `30000` counselor roster. A
separate online key may be authorized with `verification` scope to issue counselor invites and
review encrypted credentials. To
rotate, authorize a fresh operational key with the root, switch roster signing to it, and revoke
the old key. Revocation is fail-closed: no later roster submission from that key is accepted,
including a roster whose timestamp predates the revocation.

The client directory response includes both the roster and its root-signed key authorization, so
clients can verify `root -> operational key -> roster` without trusting the API. If that key is
revoked, every counsellor attestation produced by it immediately becomes `removed`, and the
response includes the root-signed cancellation as `roster_key_revocation`.

### Sensitive approval commands

For the complete local-only flow, including a temporary NIP-05 fixture and development admin key:

```bash
.venv/bin/python scripts/local_approve_org.py
# Optional when more than one application is pending:
.venv/bin/python scripts/local_approve_org.py --org-id <organization UUID>
```

Approval and suspension calls use a short-lived, one-use server challenge in addition to NIP-98.
With `ADMIN_SEC`, `ORG_ID`, and `API` set, the development helper performs the complete
challenge-bound organization approval:

```bash
python scripts/nostr_dev.py organization-approve \
  --sec "$ADMIN_SEC" --api "$API" --org-id "$ORG_ID"
```

The equivalent low-level sequence is:

```bash
SCOPE="admin:org:approve:$ORG_ID"
BODY=$(jq -nc --arg scope "$SCOPE" '{scope:$scope}')
AUTH=$(python scripts/nostr_dev.py auth --sec "$ADMIN_SEC" \
  --url "$API/v1/auth/challenges" --method POST --data "$BODY")
CHALLENGE=$(curl -fsS -X POST -H "Authorization: $AUTH" \
  -H 'Content-Type: application/json' --data "$BODY" \
  "$API/v1/auth/challenges" | jq -r .challenge)
APPROVE_AUTH=$(python scripts/nostr_dev.py auth --sec "$ADMIN_SEC" \
  --url "$API/v1/admin/orgs/$ORG_ID/approve" --method POST --data '' \
  --scope "$SCOPE" --challenge "$CHALLENGE")
curl -fsS -X POST -H "Authorization: $APPROVE_AUTH" --data '' \
  "$API/v1/admin/orgs/$ORG_ID/approve" | jq
```

Disbursement approval uses the same sequence with a `payments`-scoped operational key:

```bash
SCOPE="disbursement:approve:$DISBURSEMENT_ID"
BODY=$(jq -nc --arg scope "$SCOPE" '{scope:$scope}')
AUTH=$(python scripts/nostr_dev.py auth --sec "$PAYMENTS_SEC" \
  --url "$API/v1/auth/challenges" --method POST --data "$BODY")
CHALLENGE=$(curl -fsS -X POST -H "Authorization: $AUTH" \
  -H 'Content-Type: application/json' --data "$BODY" \
  "$API/v1/auth/challenges" | jq -r .challenge)
APPROVE_AUTH=$(python scripts/nostr_dev.py auth --sec "$PAYMENTS_SEC" \
  --url "$API/v1/disbursements/$DISBURSEMENT_ID/approve" --method POST --data '' \
  --scope "$SCOPE" --challenge "$CHALLENGE")
curl -fsS -X POST -H "Authorization: $APPROVE_AUTH" --data '' \
  "$API/v1/disbursements/$DISBURSEMENT_ID/approve" | jq
```

An organisation can't pay anything until an admin sets its limits. The scope is
`admin:org:limits:$ORG_ID`, with the same challenge sequence and a `PUT` to
`$API/v1/admin/orgs/$ORG_ID/disbursement-limits` with a body such as
`{"per_payment_cap_sat":50000,"daily_cap_sat":100000}`. The daily limit resets at midnight in
Nairobi.

### Lightning wallets and donations

Resilience connects to an **organization-controlled** Lightning wallet with a NIP-47/Nostr
Wallet Connect URI. It does not create custodial wallets or take custody of funds. The URI must
grant `get_info`, `get_balance`, `make_invoice`, `lookup_invoice`, and `pay_invoice`. Its client
secret is encrypted before storage and is never returned by the API.

Use a `payments` operational key and a one-use challenge to connect the wallet:

```text
PUT    /v1/orgs/{org_id}/wallet
GET    /v1/orgs/{org_id}/wallet
DELETE /v1/orgs/{org_id}/wallet
GET    /v1/orgs/{org_id}/wallet/balance
POST   /v1/orgs/{org_id}/wallet/invoices
```

The frontend lists approved organizations with `GET /v1/orgs`. A donor selects one and calls
`POST /v1/orgs/{org_id}/donations` with `{"amount_sat":21000}`. This public endpoint creates a
10-minute invoice directly in that organization's wallet without a donor account, name, or
email. Poll `GET /v1/donations/{donation_id}` until it returns `PAID` or `EXPIRED`; invoice strings
are removed from final records.

For emergency disbursements, the requesting counsellor still attaches the survivor's invoice
after the second approval. A `payments` key can use the manual `/paying` + `/proof` route or call
`POST /v1/disbursements/{id}/pay-with-wallet` with a scoped challenge. If the wallet request times
out, the payment stays `PAYING` and must be checked with
`POST /v1/disbursements/{id}/reconcile-wallet`; it must never be sent again blindly.

### Counselor-directory privacy

The current MVP implements public counselor discovery. Organization applications must explicitly
send `"directory_visibility": "public"`. A public kind `30000` roster exposes each counselor
association through its `p` tags if the event is published to a normal relay. Do not publish it
under the assumption that these associations are private. A future private-directory mode needs
encrypted, access-controlled discovery and is intentionally not simulated by a misleading flag.

For example, to give a counsellor on an approved organisation's roster a profile:

```bash
C1_SEC=$(printf '01%.0s' $(seq 32))
C1=$(python scripts/nostr_dev.py pubkey --sec $C1_SEC)
python scripts/nostr_dev.py profile --sec $C1_SEC --name "Counsellor Grace" \
  --specialty "Trauma support" --specialty "Legal aid" --language English --language Kiswahili \
  --response-time "Usually replies within a few hours" > /tmp/p1.json
curl -s -X PUT -H "Content-Type: application/json" --data @/tmp/p1.json \
  "http://localhost:8000/v1/orgs/$ORG_ID/counsellors/$C1/profile" | jq
curl -s "http://localhost:8000/v1/orgs/$ORG_ID/counsellors" | jq '.counsellors[] | {status, profile}'
```

### Counselor enrollment

Counselor onboarding is organization-invited and has two independent gates:

1. a `verification`-scoped organization key issues a high-entropy, single-use code;
2. the counselor claims it with NIP-98 and a kind `0` profile signed by her new local key;
3. the counselor encrypts each credential with a fresh AES-256-GCM key and NIP-44-wraps that key to
   the review key named by the invitation;
4. the organization requests another encrypted copy, rejects, or approves the application;
5. approval alone does not create a badge—the organization must publish a newer roster containing
   the counselor key. Only then is the signed profile promoted into the public directory.

Raw invite codes, filenames, and plaintext credentials are never persisted. Credential ciphertext
is deleted after every review decision. The current MVP stores the ciphertext envelope in
PostgreSQL; production should move the same opaque bytes to encrypted object storage with an
explicit retention policy.

The full route list and a signed curl walkthrough are in
[`../docs/backend/RUNBOOK.md`](../docs/backend/RUNBOOK.md#counselor-enrollment-workflow).

Protected API requests use a NIP-98 kind `27235` event. The `u` tag must contain the full public
request URL, the `method` tag must match the HTTP method, and write requests must include the SHA-256
hash of the exact request body in a `payload` tag. Send the base64-encoded event in
`Authorization: Nostr <event>`.

### Private messaging control-plane APIs

Message plaintext and ciphertext are not stored by FastAPI. Clients build NIP-17/NIP-44/NIP-59
events locally and publish them to the configured relays. These REST endpoints provide only the
authenticated control plane needed to decide who receives those events:

| Endpoint | Purpose |
|---|---|
| `GET /v1/support-groups` | Public group discovery copy; never includes members |
| `POST /v1/support-groups/{group_id}/join` | Join an open group or create a private join request |
| `GET /v1/support-groups/{group_id}/recipients` | Active-member-only routing keys and rotating opaque room ID |
| `PUT /v1/support-groups/{group_id}/routing-key` | Reissue the caller's encrypted routing key after migration |
| `POST /v1/circle/invites` | Create a one-use circle invitation |
| `POST /v1/circle/invites/claim` | Join the invitation's private circle |
| `GET /v1/circle/recipients` | Circle-member-only routing keys and rotating opaque room ID |
| `PUT /v1/circle/routing-key` | Reissue the caller's encrypted routing key after migration |
| `PUT/DELETE /v1/blocks/{peer_pubkey}` | Apply or remove a relay deny rule |
| `POST /v1/reports` | Submit a safety report; excerpts are optional and explicit |

Recipient keys are AES-256-GCM encrypted at rest and bound to the exact membership row. The API
decrypts them only for an authenticated, active room member and marks responses `Cache-Control:
no-store`. A room ID changes whenever membership changes, giving clients a clean history boundary.
The endpoint deliberately does not provide display metadata or a UI member list. Any member can
still learn the routing public keys required for NIP-17 fan-out, which is an unavoidable tradeoff
of client-side multi-recipient delivery.

After deploying migration `0009`, an existing member whose old row has no routing box should call
the relevant `PUT .../routing-key` endpoint once. Group clients may also call `POST .../join`
again; an already-active membership is preserved and its routing key is repaired.

### Counselor support requests

The existing disbursement workflow is also the backend for the counselor's **Request support**
screen:

- `POST /v1/orgs/{org_id}/disbursements` creates a request with amount, reason code, and optional
  non-identifying note. It requires a currently verified counselor plus a scoped one-use challenge.
- `GET /v1/orgs/{org_id}/disbursements` lets a counselor see only requests they created; an active
  organization `payments` key may see all organization requests. `?state=CREATED` and the other
  documented state values filter the list.
- `GET /v1/disbursements/{id}` returns one authorized request.
- `POST /v1/disbursements/{id}/approve` records the required independent payments-key approval.

No survivor pubkey, nickname, phone number, location, or account ID belongs in this record. The
survivor-facing app receives eventual wallet funds through the separate payment flow.

## Configuration

| Setting | Purpose |
|---|---|
| `DATABASE_URL` | SQLAlchemy PostgreSQL URL. For Supabase, the session pooler URL with `?sslmode=require` (see `docs/backend/SUPABASE.md`) |
| `DATABASE_POOL_SIZE`, `DATABASE_MAX_OVERFLOW` | SQLAlchemy pool per process, 5 and 10 by default; 4 and 2 on Render with Supabase |
| `PUBLIC_API_BASE` | Public API URL used to validate NIP-98 requests |
| `CORS_ORIGINS` | Comma-separated list of exact web client origins; `*` is rejected. The example allows the Vite web client on `http://localhost:5173` |
| `PLATFORM_PUBKEY` | Hex public key used to verify the signed client configuration |
| `SIGNED_CONFIG_PATH` | Path to the signed client configuration event |
| `ADMIN_PUBKEYS` | Comma-separated hex public keys allowed to administer organisations |
| `NIP05_TIMEOUT_SECONDS` | Timeout for organisation website checks |
| `NIP05_DEV_BASE_URL` | Local NIP-05 test-site override; only used when `APP_ENV` is `dev` or `test` |
| `MEMBERSHIP_BOX_KEY` | Independent high-entropy secret used to encrypt private-room routing keys at rest |
| `NWC_STORAGE_KEY` | Independent high-entropy secret used to encrypt NWC wallet client secrets at rest |
| `LIGHTNING_NETWORK` | Network an attached invoice must be for: `tbs` (signet, the default), `bc` (mainnet), `tb` (testnet) or `bcrt` (regtest) |

Do not commit `.env`, private keys, or generated signed configuration files. The example settings
are for local development only.

## Deploy on Render

`render.yaml` in the repository root describes the API. The API is built from `backend/Dockerfile`
(Python 3.12) on the `Dev` branch and runs `alembic upgrade head` on every start. Its database is a
Supabase Postgres project: create it and check it first with `docs/backend/SUPABASE.md`.

1. In Render, choose **New → Blueprint**, pick this repository and the `Dev` branch.
2. Render asks for the values the file leaves blank:
   - `DATABASE_URL`: the Supabase session pooler URL ending in `?sslmode=require`
   - `PUBLIC_API_BASE`: `https://resilience-api.onrender.com`, or the URL Render shows for the
     service, with no trailing slash
   - `CORS_ORIGINS`: the frontend's exact URL
   - `ADMIN_PUBKEYS`: the platform admins' hex public keys
   - `PLATFORM_PUBKEY`: the key printed by `scripts/sign_config.py`
3. Check the relays and sign the client configuration on your own computer, with the relay list
   from `CLIENT_RELAY_URLS` in `render.yaml` (see [Public relays](#public-relays)):

   ```bash
   export CLIENT_RELAY_URLS=wss://relay.layer.systems,wss://relay.nostrcheck.me,wss://relay.froth.zone
   .venv/bin/python scripts/check_public_relays.py && \
     PLATFORM_SECRET_HEX=<hex> .venv/bin/python scripts/sign_config.py --days 30
   ```

   The check exits with an error if any relay in the list fails, and the `&&` then stops the
   signing. The exported list overrides the `CLIENT_RELAY_URLS` in your local `.env`.

   In the service's **Environment → Secret Files**, add `client-config.signed.json` with the
   contents of `config/client-config.signed.json`. Never put the platform secret key on Render.
   The web app refuses the config once it expires, so sign it again before the 30 days are up.
4. When the deploy is live, `/healthz` returns `{"status":"ok"}` and `/v1/config` returns the
   signed event.

Render only asks for `sync: false` values when a Blueprint is first created. On an existing
Blueprint, set a new one such as `DATABASE_URL` by hand in the service's **Environment** page.

`RELAY_POLICY_HMAC_KEY`, `COUNSELOR_INVITE_HMAC_KEY`, `MEMBERSHIP_BOX_KEY` and `NWC_STORAGE_KEY`
are generated by Render; production refuses the documented development values. The Blueprint
does not include the relays or `relay-policy`, and runs the worker's jobs inside the API
(`RUN_WORKER_IN_API=true`), because the free plan has no private networking or background
workers. On the free plan the API sleeps after 15 minutes without requests; the jobs pause with it
and run again within a minute of the next request. If you later run `python -m app.worker` as
its own service, set `RUN_WORKER_IN_API=false` so the jobs do not run twice.

### Public relays

Staging uses three hosted relays instead of our own `relay-1` and `relay-2`:
`wss://relay.layer.systems`, `wss://relay.nostrcheck.me` and `wss://relay.froth.zone`. They were
picked because, like our relays, they give a gift wrap only to its logged-in (NIP-42) recipient,
however a stranger words the request. Of about 50 public relays that answered on 24 December
2026, these were the only three.

The rest are unusable or leak. Most that accept gift wraps (nos.lol, relay.primal.net, nostr.mom
and others) serve them to anyone. Some refuse a request for one person's gift wraps but hand
every gift wrap they hold to any logged-in key that asks for the whole kind (nip17.com). Neither
reveals message content, but both reveal which accounts receive messages and when.
`scripts/check_public_relays.py` tests delivery and each of those requests, and fails a relay
that leaks, does not deliver, or does not answer.

Hosted relays change and disappear without notice: of the first three chosen for staging, one
(`auth.nostr1.com`) was shut down three days later. Chat kept working in a test with one of the
three relays down, which is why the config lists three and not two. Run the check before every
signing and whenever chat stops arriving, and replace a failing relay by signing a new config.

Without our relays there is no `relay-policy`, so on staging:

- **Blocking does not stop messages.** `PUT /v1/blocks/{pubkey}` is recorded, but only
  `relay-policy` enforced it. A blocked account can still deliver to the person who blocked it.
- **Anyone can message anyone.** Our relays only accepted a gift wrap between a counsellor and a
  client, members of the same group or circle, or a sender and their own copy. Hosted relays
  accept any wrap to any key.
- **Retention is the relay operator's.** The app still sets a 7-day NIP-40 `expiration` and all
  three relays list NIP-40, but we cannot check that they delete on time or keep no logs.
- **Someone else runs them.** The operators can see which keys log in, receive wraps and from
  which IP addresses. `relay.froth.zone` is one person's relay and describes itself as "use at
  your own peril"; `relay.nostrcheck.me` is the only one of the three that publishes a privacy
  policy and terms.

This is acceptable for staging with fictional data. Before real survivors use the app, either
run our own relays again or move blocking and relationship checks into the web app.
