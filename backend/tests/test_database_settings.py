"""Database settings for a hosted Postgres such as Supabase."""

import pytest
from pydantic import ValidationError

from app.db.session import make_engine
from app.settings import Settings

POOLER = "postgresql+psycopg://postgres.abcdefghijklmnopqrst:s3cret-pw@aws-1-eu-central-1.pooler.supabase.com"
DIRECT = "postgresql+psycopg://postgres:s3cret-pw@db.abcdefghijklmnopqrst.supabase.co"
STRONG = "x" * 32


def test_pool_defaults_match_sqlalchemy_and_can_be_lowered():
    assert (Settings().database_pool_size, Settings().database_max_overflow) == (5, 10)
    engine = make_engine(Settings(database_pool_size=3, database_max_overflow=1))
    assert (engine.pool.size(), engine.pool._max_overflow) == (3, 1)
    engine.dispose()


@pytest.mark.parametrize("size, overflow", [(0, 0), (1, -1)])
def test_pool_sizes_must_be_usable(size, overflow):
    with pytest.raises(ValidationError):
        Settings(database_pool_size=size, database_max_overflow=overflow)


@pytest.mark.parametrize(
    "url",
    [
        f"{POOLER}:5432/postgres?sslmode=require",
        f"{POOLER}:5432/postgres?sslmode=verify-full&sslrootcert=/etc/secrets/supabase.crt",
        f"{DIRECT}:5432/postgres?sslmode=require",
        "postgresql://postgres.ref:pw@aws-0-eu-central-1.pooler.supabase.com:5432/postgres?sslmode=require",
        # Non-Supabase hosts are left alone (local Docker, CI, Render's internal network).
        "postgresql+psycopg://resilience:resilience@localhost:5433/resilience",
        "postgresql://resilience:pw@dpg-abc123-a/resilience",
    ],
)
def test_accepted_database_urls(url):
    assert Settings(database_url=url).database_url == url


@pytest.mark.parametrize(
    "url, reason",
    [
        (f"{POOLER}:5432/postgres", "sslmode"),
        (f"{POOLER}:5432/postgres?sslmode=prefer", "sslmode"),
        (f"{DIRECT}:5432/postgres?sslmode=disable", "sslmode"),
        (f"{POOLER}:6543/postgres?sslmode=require", "6543"),
        (f"{DIRECT}:6543/postgres?sslmode=require", "6543"),
        ("not a url", "DATABASE_URL"),
    ],
)
def test_refused_database_urls(url, reason):
    with pytest.raises(ValidationError) as error:
        Settings(database_url=url)
    assert reason in str(error.value)


def test_validation_errors_never_echo_the_value():
    # Startup errors land in hosting logs; they must not carry the database password or a key.
    with pytest.raises(ValidationError) as error:
        Settings(database_url=f"{POOLER}:6543/postgres")
    assert "s3cret-pw" not in str(error.value)
    with pytest.raises(ValidationError) as error:
        Settings(app_env="prod", relay_policy_hmac_key="short-but-secret")
    assert "short-but-secret" not in str(error.value)


@pytest.mark.parametrize(
    "field",
    ["relay_policy_hmac_key", "membership_box_key", "counselor_invite_hmac_key", "nwc_storage_key"],
)
def test_production_refuses_the_documented_development_keys(field):
    strong = {
        "relay_policy_hmac_key": STRONG,
        "membership_box_key": STRONG,
        "counselor_invite_hmac_key": STRONG,
        "nwc_storage_key": STRONG,
    }
    assert Settings(app_env="production", **strong)
    default = Settings.model_fields[field].default
    with pytest.raises(ValidationError) as error:
        Settings(app_env="production", **{**strong, field: default})
    assert field.upper() in str(error.value)
    # Development and tests keep working with the documented values.
    assert Settings(app_env="dev", **{**strong, field: default})
