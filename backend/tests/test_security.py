"""Defesas: read-only, guarda de SQL, autorização, rate limit e headers."""

import sqlite3

import pytest

from metricshub.errors import BadRequest, QueryFailed
from metricshub.sql_guard import validate_readonly_sql


# --------------------------------------------------------------------------- #
# Banco: somente leitura real
# --------------------------------------------------------------------------- #
def test_connection_is_readonly_even_with_authorizer_bypass(app, db_path):
    registry = app.extensions["metricshub.registry"]
    db = registry.open("test")
    try:
        with pytest.raises(QueryFailed):
            db.execute("INSERT INTO customers (name) VALUES ('intruso')")
        with pytest.raises(QueryFailed):
            db.execute("DROP TABLE customers")
        with pytest.raises(QueryFailed):
            db.execute("PRAGMA writable_schema = ON")
    finally:
        db.close()

    # O arquivo não foi alterado
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 25
    conn.close()


def test_timeout_interrupts_long_query(app):
    registry = app.extensions["metricshub.registry"]
    app.extensions["metricshub.registry"]._settings.database.query_timeout_ms = 50
    db = registry.open("test")
    from metricshub.errors import QueryTimeout

    try:
        with pytest.raises(QueryTimeout):
            db.execute(
                "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) "
                "SELECT COUNT(*) FROM c"
            )
    finally:
        db.close()
        app.extensions["metricshub.registry"]._settings.database.query_timeout_ms = 2000


def test_identifiers_are_quoted():
    from metricshub.db import quote_identifier

    assert quote_identifier('nome"estranho') == '"nome""estranho"'
    with pytest.raises(QueryFailed):
        quote_identifier("a\x00b")


# --------------------------------------------------------------------------- #
# Guarda de SQL
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "  select * from customers;  ",
        "WITH x AS (SELECT 1) SELECT * FROM x",
        "EXPLAIN QUERY PLAN SELECT * FROM orders",
    ],
)
def test_valid_readonly_statements(sql):
    assert validate_readonly_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM customers",
        "UPDATE customers SET name = 'x'",
        "DROP TABLE customers",
        "ATTACH DATABASE '/tmp/x.db' AS x",
        "PRAGMA writable_schema = ON",
        "SELECT 1; DROP TABLE customers",
        "/* comentário */ DROP TABLE customers",
        "SELECT load_extension('evil')",
        "",
        "x" * 11_000,
    ],
)
def test_rejected_statements(sql):
    with pytest.raises(BadRequest):
        validate_readonly_sql(sql)


def test_raw_sql_endpoint_is_disabled_by_default(client):
    response = client.post("/api/sql/test/query", json={"sql": "SELECT 1"})
    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "forbidden"


def test_raw_sql_endpoint_when_enabled(client):
    app = client.application
    app.config["RAW_SQL_ENABLED"] = True
    ok = client.post("/api/sql/test/query", json={"sql": "SELECT COUNT(*) FROM customers"})
    assert ok.status_code == 200
    assert ok.get_json()["rows"] == [[25]]

    blocked = client.post("/api/sql/test/query", json={"sql": "DELETE FROM customers"})
    assert blocked.status_code == 400


# --------------------------------------------------------------------------- #
# Autenticação / headers
# --------------------------------------------------------------------------- #
def test_loopback_mode_blocks_remote_addresses(app):
    app.extensions["metricshub.settings"].security.auth_mode = "loopback"

    def remote_client():
        return app.test_client()

    remote = remote_client()
    response = remote.get("/api/databases", environ_overrides={"REMOTE_ADDR": "8.8.4.4"})
    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "forbidden"

    local = remote.get("/api/databases", environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
    assert local.status_code == 200


def test_token_mode_requires_matching_token(app):
    settings = app.extensions["metricshub.settings"]
    settings.security.auth_mode = "token"
    settings.security.api_token = "s3gr3d0-super-secreto-123"
    client = app.test_client()

    assert client.get("/api/databases").status_code == 401
    assert client.get("/api/databases", headers={"X-API-Token": "errado"}).status_code == 401

    ok = client.get("/api/databases", headers={"X-API-Token": settings.security.api_token})
    assert ok.status_code == 200
    bearer = client.get(
        "/api/databases", headers={"Authorization": f"Bearer {settings.security.api_token}"}
    )
    assert bearer.status_code == 200

    # health permanece público para probes de infraestrutura
    assert client.get("/api/health").status_code == 200


def test_security_headers_on_spa(client):
    response = client.get("/")
    assert response.status_code == 200
    csp = response.headers.get("Content-Security-Policy", "")
    assert "script-src 'self'" in csp
    assert "frame-ancestors" in csp
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "no-referrer"


def test_rate_limit_returns_429(app):
    """Exercita o limiter diretamente (o middleware é montado no create_app)."""
    from metricshub.security import RateLimiter

    limiter = RateLimiter(per_minute=3, burst=0)
    results = [limiter.check("10.0.0.1") for _ in range(6)]
    assert results[0][0] is True
    assert any(allowed is False for allowed, _ in results)
    assert results[-1][1] >= 1  # Retry-After positivo
