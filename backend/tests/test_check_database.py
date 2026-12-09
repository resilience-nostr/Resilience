import json
import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text

from app.db.session import get_engine
from tests.conftest import BACKEND_DIR

sys.path.insert(0, str(Path(BACKEND_DIR) / "scripts"))
import check_database  # noqa: E402

# Membership lets a non-superuser test role (like Supabase's postgres) switch to and drop it.
CREATE_PROBE = "CREATE ROLE {role} NOLOGIN; GRANT {role} TO CURRENT_USER"


def _failures(checks):
    return [c for c in checks if c.status == "FAIL"]


def test_a_migrated_local_database_passes():
    with get_engine().connect() as conn:
        checks = check_database.database_checks(conn, host="localhost", ssl_in_use=False)
    assert _failures(checks) == []
    assert {c.name for c in checks} >= {"TLS", "Migrations", "Row security", "API roles"}


@pytest.mark.parametrize(
    "host, ssl_in_use, require, status",
    [
        ("aws-1-eu-central-1.pooler.supabase.com", True, False, "PASS"),
        ("aws-1-eu-central-1.pooler.supabase.com", False, False, "FAIL"),
        ("db.abcdefghijklmnopqrst.supabase.co", False, False, "FAIL"),
        ("db.internal.example", False, True, "FAIL"),
        ("localhost", False, False, "PASS"),
        (None, False, False, "PASS"),  # Unix socket
        ("dpg-abc123-a", False, False, "INFO"),  # a private network name
    ],
)
def test_tls(host, ssl_in_use, require, status):
    assert check_database.tls_check(host, ssl_in_use, require).status == status


def test_a_table_without_row_security_fails():
    with get_engine().begin() as conn:
        conn.execute(text("CREATE TABLE probe_open (id int)"))
        try:
            check = check_database.row_security_check(conn)
        finally:
            conn.execute(text("DROP TABLE probe_open"))
    assert (check.status, "probe_open" in check.detail) == ("FAIL", True)


def test_grants_to_hosted_api_roles_fail():
    with get_engine().begin() as conn:
        conn.execute(
            text(f"DROP ROLE IF EXISTS probe_anon; {CREATE_PROBE.format(role='probe_anon')}")
        )
    try:
        with get_engine().begin() as conn:
            assert check_database.api_roles_check(conn, roles=("probe_anon",)).status == "PASS"
            conn.execute(text("GRANT SELECT ON organizations TO probe_anon"))
            conn.execute(
                text(
                    "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO probe_anon"
                )
            )
            check = check_database.api_roles_check(conn, roles=("probe_anon",))
            conn.execute(
                text(
                    "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM probe_anon"
                )
            )
    finally:
        with get_engine().begin() as conn:
            conn.execute(text("DROP OWNED BY probe_anon; DROP ROLE probe_anon"))
    assert check.status == "FAIL"
    assert "organizations" in check.detail and "new tables" in check.detail


def test_no_hosted_api_roles_passes():
    with get_engine().connect() as conn:
        check = check_database.api_roles_check(conn, roles=("no_such_role_here",))
    assert check.status == "PASS"


def test_an_app_role_that_row_security_would_hide_rows_from_fails():
    with get_engine().begin() as conn:
        conn.execute(
            text(f"DROP ROLE IF EXISTS probe_app; {CREATE_PROBE.format(role='probe_app')}")
        )
    try:
        with get_engine().begin() as conn:
            assert check_database.app_access_check(conn).status == "PASS"
            conn.execute(text("GRANT USAGE ON SCHEMA public TO probe_app"))
            conn.execute(text("SET LOCAL ROLE probe_app"))
            check = check_database.app_access_check(conn)
    finally:
        with get_engine().begin() as conn:
            conn.execute(text("DROP OWNED BY probe_app; DROP ROLE probe_app"))
    assert check.status == "FAIL" and "probe_app" in check.detail


def _client(status: int, body: object) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["apikey"] == "anon-key"
        assert request.url.path == "/rest/v1/organizations"
        return httpx.Response(status, content=json.dumps(body))

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    "status, body, expected",
    [
        (401, {"code": "42501", "message": "permission denied for table organizations"}, "PASS"),
        (404, {"message": "not found"}, "PASS"),
        (200, [{"id": "a"}], "FAIL"),
        (200, [], "FAIL"),
    ],
)
def test_data_api_probe(status, body, expected):
    check = check_database.data_api_check(
        "https://abcdefghijklmnopqrst.supabase.co/", "anon-key", client=_client(status, body)
    )
    assert check.status == expected


def test_data_api_probe_with_an_unexpected_body_fails():
    client = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>"))
    )
    check = check_database.data_api_check("https://ref.supabase.co", "anon-key", client=client)
    assert check.status == "FAIL"


def test_data_api_probe_is_skipped_without_credentials():
    assert check_database.data_api_check(None, None).status == "SKIP"
