from functools import lru_cache
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

# Supabase's direct connection (db.<ref>.supabase.co) and shared pooler (*.pooler.supabase.com).
SUPABASE_HOST_SUFFIXES = (".supabase.co", ".supabase.com")
TLS_SSLMODES = {"require", "verify-ca", "verify-full"}


class Settings(BaseSettings):
    # Startup errors end up in hosting logs, so they never echo a value: DATABASE_URL carries the
    # database password and several other settings are keys.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    app_env: str = "dev"
    database_url: str = "postgresql+psycopg://resilience:resilience@localhost:5432/resilience"
    # SQLAlchemy connection pool per process (API, worker, relay-policy). On Supabase's session
    # pooler every open connection holds one of the project's pooled Postgres connections (15 on
    # the free plan), so keep the sum over all processes below that. See docs/backend/SUPABASE.md.
    database_pool_size: int = Field(default=5, ge=1)
    database_max_overflow: int = Field(default=10, ge=0)
    # The URL clients sign in NIP-98. Behind a TLS proxy FastAPI sees an internal URL,
    # so the expected URL is always built from this, never from request.url.
    public_api_base: str = "http://localhost:8000"
    # 5173 is the Vite dev server of the web client; 3000 is kept for the Next.js prototype.
    cors_origins: Annotated[list[str], NoDecode] = [
        "http://localhost:5173",
        "http://localhost:3000",
    ]
    platform_pubkey: str | None = None
    signed_config_path: str = "config/client-config.signed.json"
    # Comma-separated public websocket URLs embedded in the signed client config. Keeping these
    # in the deployment environment makes local/staging/production swaps explicit.
    client_relay_urls: Annotated[list[str], NoDecode] = [
        "ws://localhost:7777",
        "ws://localhost:7778",
    ]
    approved_orgs_list: str | None = None
    nip98_window_seconds: int = 60
    sensitive_challenge_seconds: int = 120
    relay_policy_hmac_key: str = "dev-only-change-me"
    # Recoverable member routing keys are encrypted separately from relay-policy HMACs.
    membership_box_key: str = "dev-only-membership-box-key-change-me"
    counselor_invite_hmac_key: str = "dev-only-invite-key-change-me"
    relay_policy_port: int = 50051
    guest_event_max_seconds: int = 300
    account_event_max_seconds: int = 30 * 24 * 60 * 60
    disbursement_approval_threshold: int = 2
    # Hex pubkeys allowed to approve and suspend organisations (comma separated).
    admin_pubkeys: Annotated[list[str], NoDecode] = []
    nip05_timeout_seconds: float = 5.0
    # Dev and test only: fetch nostr.json from this base URL instead of https://<domain>.
    # Ignored unless APP_ENV is "dev" or "test".
    nip05_dev_base_url: str | None = None
    # BOLT11 network an attached invoice must be for: bc, tb, bcrt or tbs (signet).
    lightning_network: str = "tbs"
    # Encrypts NWC client secrets before they enter PostgreSQL. Use a secret-manager value in prod.
    nwc_storage_key: str = "dev-only-nwc-storage-key-change-me"
    nwc_timeout_seconds: float = 12.0
    # Optional Origin for outbound relay websocket handshakes. Leave empty unless a relay needs it.
    nwc_relay_origin: str | None = None
    nwc_user_agent: str = "Resilience/0.1 NWC"
    donation_min_sat: int = 100
    donation_max_sat: int = 10_000_000
    # Run the background jobs (app/worker.py) in a thread of the API process instead of a separate
    # worker. For hosts where a second process costs extra, such as Render's free plan. Leave off
    # wherever `python -m app.worker` runs, or the jobs run twice.
    run_worker_in_api: bool = False

    @field_validator("database_url")
    @classmethod
    def hosted_database_url(cls, v: str) -> str:
        try:
            url = make_url(v)
        except ArgumentError:
            raise ValueError("DATABASE_URL is not a valid database URL") from None
        if (url.host or "").lower().endswith(SUPABASE_HOST_SUFFIXES):
            if url.query.get("sslmode") not in TLS_SSLMODES:
                raise ValueError(
                    "DATABASE_URL for Supabase must use TLS: add ?sslmode=require (or verify-full)"
                )
            if url.port == 6543:
                raise ValueError(
                    "DATABASE_URL must use Supabase's session pooler or direct connection on port "
                    "5432, not transaction mode on 6543: the backend keeps its own connection pool "
                    "and psycopg prepares repeated statements, which transaction mode breaks"
                )
        return v

    @field_validator("cors_origins", mode="before")
    @classmethod
    def split_origins(cls, v: object) -> object:
        if isinstance(v, str):
            v = [o.strip() for o in v.split(",") if o.strip()]
        if isinstance(v, list) and "*" in v:
            raise ValueError("CORS_ORIGINS must list exact origins, never '*'")
        return v

    @field_validator("admin_pubkeys", mode="before")
    @classmethod
    def split_admins(cls, v: object) -> object:
        if isinstance(v, str):
            v = [k.strip().lower() for k in v.split(",") if k.strip()]
        for key in v if isinstance(v, list) else []:
            if len(key) != 64 or not set(key) <= set("0123456789abcdef"):
                raise ValueError("ADMIN_PUBKEYS must be 64-character hex pubkeys (not npub)")
        return v

    @field_validator("client_relay_urls", mode="before")
    @classmethod
    def split_relays(cls, v: object) -> object:
        if isinstance(v, str):
            v = [url.strip() for url in v.split(",") if url.strip()]
        if not isinstance(v, list) or len(set(v)) < 2:
            raise ValueError("CLIENT_RELAY_URLS must contain at least two distinct relay URLs")
        return v

    @field_validator("public_api_base")
    @classmethod
    def strip_slash(cls, v: str) -> str:
        return v.rstrip("/")

    @field_validator(
        "relay_policy_hmac_key",
        "membership_box_key",
        "counselor_invite_hmac_key",
        "nwc_storage_key",
    )
    @classmethod
    def strong_policy_key(cls, v: str, info) -> str:
        # Tests and local development deliberately use a documented throwaway value.
        app_env = info.data.get("app_env", "dev")
        if app_env in {"prod", "production"}:
            if len(v.encode()) < 32:
                raise ValueError(
                    f"{info.field_name.upper()} must be at least 32 bytes in production"
                )
            # The documented defaults are public, and two of them are long enough to pass the
            # length check, which left NWC wallet secrets encrypted with a published key.
            if v.startswith("dev-only"):
                raise ValueError(
                    f"{info.field_name.upper()} is the documented development value; set a unique "
                    "secret in production (openssl rand -hex 32)"
                )
        return v

    @field_validator("disbursement_approval_threshold")
    @classmethod
    def multiparty_threshold(cls, v: int) -> int:
        if v < 2:
            raise ValueError("DISBURSEMENT_APPROVAL_THRESHOLD must be at least 2")
        return v

    @field_validator("lightning_network")
    @classmethod
    def valid_lightning_network(cls, value: str) -> str:
        if value not in {"bc", "tb", "bcrt", "tbs"}:
            raise ValueError("LIGHTNING_NETWORK must be bc, tb, bcrt, or tbs")
        return value

    @field_validator("nwc_timeout_seconds")
    @classmethod
    def valid_nwc_timeout(cls, value: float) -> float:
        if not 2 <= value <= 60:
            raise ValueError("NWC_TIMEOUT_SECONDS must be between 2 and 60")
        return value

    @field_validator("donation_min_sat", "donation_max_sat")
    @classmethod
    def valid_donation_limit(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("donation limits must be positive")
        return value

    @field_validator(
        "platform_pubkey",
        "nip05_dev_base_url",
        "approved_orgs_list",
        "nwc_relay_origin",
        mode="before",
    )
    @classmethod
    def empty_is_none(cls, v: object) -> object:
        return v or None


@lru_cache
def get_settings() -> Settings:
    return Settings()
