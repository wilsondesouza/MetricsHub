"""IP real atrás de proxy reverso (X-Forwarded-For) e suas armadilhas.

Cenário do usuário: Nginx em 127.0.0.1:443 -> Flask em 127.0.0.1:7050.
Sem tratar X-Forwarded-For, TODOS os clientes apareceriam como 127.0.0.1 e
auth_mode=local + rate limit ficariam inúteis (e um XFF forjado permitiria
burlar as duas coisas).
"""

from __future__ import annotations

from metricshub.security import resolve_client_ip
from tests.conftest import _seed


def _make_app(tmp_path, trusted: list[str], auth_mode: str = "local"):
    from metricshub import create_app

    db_path = tmp_path / "proxy.db"
    _seed(db_path)
    trusted_repr = ", ".join(f'"{entry}"' for entry in trusted)
    config = tmp_path / "proxy.toml"
    config.write_text(
        f"""
[server]
trusted_proxies = [{trusted_repr}]

[security]
auth_mode = "{auth_mode}"
rate_limit.enabled = false

[[databases]]
id = "test"
name = "T"
path = "{db_path.as_posix()}"
""",
        encoding="utf-8",
    )
    application = create_app(config)
    application.config.update(TESTING=True)
    return application


def test_forwarded_ip_is_used_when_proxy_is_trusted(tmp_path):
    app = _make_app(tmp_path, trusted=["127.0.0.1"])
    client = app.test_client()

    # Nginx encaminha o cliente da LAN
    response = client.get(
        "/api/health",
        headers={"X-Forwarded-For": "192.168.1.50"},
    )
    assert response.status_code == 200

    with app.test_request_context(
        "/api/databases", headers={"X-Forwarded-For": "192.168.1.50"},
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
    ):
        assert resolve_client_ip() == "192.168.1.50"


def test_forwarded_ip_is_ignored_when_proxy_is_untrusted(tmp_path):
    app = _make_app(tmp_path, trusted=["10.9.9.9"])
    client = app.test_client()

    # Cliente externo tenta forjar o header; REMOTE_ADDR é público
    with app.test_request_context(
        "/api/databases",
        headers={"X-Forwarded-For": "10.0.0.1"},
        environ_overrides={"REMOTE_ADDR": "8.8.8.8"},
    ):
        assert resolve_client_ip() == "8.8.8.8"

    response = client.get(
        "/api/databases",
        headers={"X-Forwarded-For": "10.0.0.1"},
        environ_overrides={"REMOTE_ADDR": "8.8.8.8"},
    )
    assert response.status_code == 403


def test_chain_is_walked_from_the_right(tmp_path):
    """Cadeia 'cliente, proxy1, proxy2': vale o primeiro à esquerda dos confiáveis."""
    app = _make_app(tmp_path, trusted=["127.0.0.1", "10.0.0.0/8"])
    with app.test_request_context(
        "/api/databases",
        headers={"X-Forwarded-For": "198.51.100.20, 10.1.2.3, 127.0.0.1"},
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
    ):
        assert resolve_client_ip() == "198.51.100.20"


def test_spoofed_leftmost_entry_is_not_trusted_when_proxy_is_not_trusted(tmp_path):
    """Sem proxy confiável, um XFF forjado não pode virar 'acesso local'."""
    app = _make_app(tmp_path, trusted=["127.0.0.1"], auth_mode="loopback")
    client = app.test_client()

    response = client.get(
        "/api/databases",
        headers={"X-Forwarded-For": "127.0.0.1"},
        environ_overrides={"REMOTE_ADDR": "8.8.8.8"},
    )
    assert response.status_code == 403


def test_local_mode_allows_private_client_through_proxy(tmp_path):
    app = _make_app(tmp_path, trusted=["127.0.0.1"])
    client = app.test_client()

    lan = client.get(
        "/api/databases",
        headers={"X-Forwarded-For": "192.168.0.10"},
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert lan.status_code == 200

    public = client.get(
        "/api/databases",
        headers={"X-Forwarded-For": "8.8.8.8"},
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert public.status_code == 403


def test_rate_limit_keys_on_real_client_ip(tmp_path):
    """Limiter não deve contar todos os clientes atrás do Nginx como um só."""
    from metricshub.security import RateLimiter

    limiter = RateLimiter(per_minute=2, burst=0)
    assert limiter.check("192.168.0.10")[0] is True
    assert limiter.check("192.168.0.10")[0] is True
    # Terceiro hit do mesmo cliente é bloqueado...
    assert limiter.check("192.168.0.10")[0] is False
    # ...mas um vizinho distinto não é afetado (sem "um cliente DoS-a todos").
    assert limiter.check("192.168.0.11")[0] is True


def test_invalid_trusted_proxy_entries_are_ignored(tmp_path):
    app = _make_app(tmp_path, trusted=["127.0.0.1", "nao-e-ip", "10.0.0.0/99"])
    assert app.extensions["metricshub.trusted_proxies"]
    client = app.test_client()
    response = client.get(
        "/api/databases",
        headers={"X-Forwarded-For": "192.168.1.10"},
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert response.status_code == 200


# --------------------------------------------------------------------------- #
# Regressões encontradas em teste com Nginx real (1.26.3)
# --------------------------------------------------------------------------- #
def test_ipv4_mapped_remote_addr_matches_ipv4_trusted_proxy(tmp_path):
    """Nginx com proxy_pass em 'localhost' abre socket IPv6 (::ffff:127.0.0.1).

    Sem normalizar, '127.0.0.1' em trusted_proxies não casaria e todo o
    X-Forwarded-For seria ignorado silenciosamente.
    """
    app = _make_app(tmp_path, trusted=["127.0.0.1"])
    with app.test_request_context(
        "/api/databases",
        headers={"X-Forwarded-For": "192.168.1.50"},
        environ_overrides={"REMOTE_ADDR": "::ffff:127.0.0.1"},
    ):
        assert resolve_client_ip() == "192.168.1.50"


def test_ipv4_mapped_chain_entries_are_normalized(tmp_path):
    app = _make_app(tmp_path, trusted=["127.0.0.1"])
    with app.test_request_context(
        "/api/databases",
        headers={"X-Forwarded-For": "192.168.1.50, ::ffff:127.0.0.1"},
        environ_overrides={"REMOTE_ADDR": "::ffff:127.0.0.1"},
    ):
        assert resolve_client_ip() == "192.168.1.50"


def test_cgnat_is_treated_as_internal(tmp_path):
    """100.64.0.0/10 (CGNAT/Tailscale) não é 'private' no ipaddress, mas é interna."""
    app = _make_app(tmp_path, trusted=["127.0.0.1"])
    client = app.test_client()
    response = client.get(
        "/api/databases",
        headers={"X-Forwarded-For": "100.64.0.7"},
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert response.status_code == 200


def test_public_ipv6_is_rejected_in_local_mode(tmp_path):
    app = _make_app(tmp_path, trusted=["::1"])
    client = app.test_client()
    response = client.get(
        "/api/databases",
        headers={"X-Forwarded-For": "2a00:1450:4001:80b::200e"},
        environ_overrides={"REMOTE_ADDR": "::1"},
    )
    assert response.status_code == 403
