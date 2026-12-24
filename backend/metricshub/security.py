"""Autenticação, rate limiting, headers e CORS."""

from __future__ import annotations

import hmac
import ipaddress
import logging
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from typing import Any

from flask import Flask, Response, current_app, g, request

from .errors import Forbidden
from .settings import AppSettings

logger = logging.getLogger("metricshub.security")

_LOCAL_ADDRESSES = {"127.0.0.1", "::1", "localhost"}
_PUBLIC_PREFIXES = ("/api/health",)


# Faixas que o ``ipaddress`` não classifica como privadas mas que são internas
# na prática: CGNAT (RFC 6598, comum em provedores e em VPNs como Tailscale).
_INTERNAL_NETWORKS = tuple(
    ipaddress.ip_network(cidr) for cidr in ("100.64.0.0/10",)
)


def _normalize_ip(address: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Converte para ``ipaddress`` e desfaz o mapeamento IPv4-em-IPv6.

    Sockets dual-stack entregam ``::ffff:127.0.0.1`` em vez de ``127.0.0.1``.
    Sem normalizar, uma entrada ``trusted_proxies = ["127.0.0.1"]`` não casaria
    com o proxy e o ``X-Forwarded-For`` seria ignorado por completo.
    """
    if not address:
        return None
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return None
    mapped = getattr(ip, "ipv4_mapped", None)
    return mapped or ip


def _is_private_ip(address: str | None) -> bool:
    """RFC1918 + link-local + loopback + CGNAT (usado pelo modo 'local')."""
    ip = _normalize_ip(address)
    if ip is None:
        return False
    return (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or any(ip in network for network in _INTERNAL_NETWORKS)
    )


class RateLimiter:
    """Janela deslizante em memória (por IP)."""

    def __init__(self, per_minute: int, burst: int) -> None:
        self._per_minute = per_minute
        self._burst = burst
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        window = 60.0
        with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] > window:
                hits.popleft()
            limit = self._per_minute + self._burst
            if len(hits) >= limit:
                retry_after = int(window - (now - hits[0])) + 1
                return False, retry_after
            hits.append(now)
        return True, 0


def _parse_networks(entries: list[str]) -> list[ipaddress._BaseNetwork]:
    networks: list[ipaddress._BaseNetwork] = []
    for entry in entries:
        candidate = (entry or "").strip()
        if not candidate:
            continue
        try:
            network = ipaddress.ip_network(candidate, strict=False)
        except ValueError:
            logger.warning("trusted_proxies: entrada inválida ignorada: %r", entry)
            continue
        networks.append(network)
    return networks


def _is_trusted_proxy(address: str | None, networks: list[ipaddress._BaseNetwork]) -> bool:
    ip = _normalize_ip(address)
    if ip is None:
        return False
    return any(ip in network for network in networks)


def resolve_client_ip() -> str:
    """IP real do cliente, considerando apenas proxies explicitamente confiáveis.

    Percorre ``X-Forwarded-For`` da direita para a esquerda (o último elemento é
    o mais próximo do servidor) e para no primeiro endereço que não seja um
    proxy confiável. Sem ``trusted_proxies`` corretamente configurado, qualquer
    cliente poderia forjar o próprio IP e anular auth_mode=local e o rate limit.
    """
    remote = request.remote_addr or ""
    normalized_remote = _normalize_ip(remote)
    networks = current_app.extensions.get("metricshub.trusted_proxies") or []
    if not _is_trusted_proxy(remote, networks):
        return str(normalized_remote or remote)

    forwarded = request.headers.get("X-Forwarded-For", "")
    chain = [part.strip() for part in forwarded.split(",") if part.strip()]
    for candidate in reversed(chain):
        ip = _normalize_ip(candidate)
        if ip is None:
            continue
        if not _is_trusted_proxy(str(ip), networks):
            return str(ip)
    return str(normalized_remote or remote)


def client_key() -> str:
    return resolve_client_ip() or "unknown"


def is_loopback_request() -> bool:
    ip = _normalize_ip(resolve_client_ip())
    if ip is None:
        return False
    return ip.is_loopback or str(ip) in _LOCAL_ADDRESSES


def setup_security(app: Flask, settings: AppSettings) -> None:
    app.extensions["metricshub.trusted_proxies"] = _parse_networks(
        settings.server.trusted_proxies
    )
    limiter = RateLimiter(
        settings.security.rate_limit.requests_per_minute,
        settings.security.rate_limit.burst,
    ) if settings.security.rate_limit.enabled else None

    @app.before_request
    def guard() -> Response | None:
        g.request_id = request.headers.get("X-Request-ID", "")[:64] or _new_request_id()

        if request.path in {"/api/health"}:
            return None

        if limiter is not None:
            allowed, retry_after = limiter.check(client_key())
            if not allowed:
                response = _json_error(
                    "rate_limited",
                    "Muitas requisições. Tente novamente em instantes.",
                    429,
                )
                response.headers["Retry-After"] = str(retry_after)
                return response

        mode = settings.security.auth_mode
        if mode == "none":
            return None
        if mode == "loopback" and not is_loopback_request():
            return _json_error(
                "forbidden",
                "Acesso permitido apenas a partir do próprio host. "
                "Use security.auth_mode='token' para acesso remoto.",
                403,
            )
        if mode == "local" and not _is_private_ip(resolve_client_ip()):
            return _json_error(
                "forbidden",
                "Acesso permitido apenas a partir do host ou de rede privada. "
                "Use security.auth_mode='token' para acesso remoto.",
                403,
            )
        if mode == "token":
            provided = request.headers.get("X-API-Token") or ""
            header = request.headers.get("Authorization", "")
            if header.lower().startswith("bearer "):
                provided = header[7:].strip()
            # Lido a cada requisição: permite rotação de token sem reiniciar o processo.
            expected = settings.security.api_token
            if not expected or not provided or not hmac.compare_digest(provided, expected):
                return _json_error("unauthorized", "Token de API ausente ou inválido.", 401)
        return None

    @app.after_request
    def security_headers(response: Response) -> Response:
        if not request.path.startswith("/api/"):
            # Headers adequados para o SPA (sem inline scripts, fontes externas permitidas)
            embed = settings.security.allow_embedding
            frame_ancestors = "'self' https://*.e2b.app" if embed else "'none'"
            csp = (
                "default-src 'self'; "
                "script-src 'self'; "
                "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                "font-src 'self' data: https://fonts.gstatic.com; "
                "img-src 'self' data:; "
                "connect-src 'self'; "
                f"frame-ancestors {frame_ancestors}; "
                "base-uri 'self'; form-action 'self'"
            )
            response.headers.setdefault("Content-Security-Policy", csp)
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            if not embed:
                response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Referrer-Policy", "no-referrer")
            response.headers.setdefault(
                "Permissions-Policy", "geolocation=(), microphone=(), camera=()"
            )
        response.headers.setdefault("X-Request-ID", getattr(g, "request_id", ""))
        return response

    if settings.security.cors_origins:
        try:
            from flask_cors import CORS

            CORS(
                app,
                resources={r"/api/*": {"origins": settings.security.cors_origins}},
                methods=["GET", "POST"],
                allow_headers=["Content-Type", "Authorization", "X-API-Token", "X-Request-ID"],
                max_age=600,
            )
        except ImportError:  # pragma: no cover
            app.logger.warning("flask-cors não instalado; CORS desabilitado.")
    else:
        app.logger.info(
            "CORS desabilitado. Em desenvolvimento, use o proxy do Vite (/api -> :7050)."
        )


def _json_error(code: str, message: str, status: int) -> Response:
    from flask import jsonify

    response = jsonify({"error": {"code": code, "message": message}})
    response.status_code = status
    return response


def _new_request_id() -> str:
    import uuid

    return uuid.uuid4().hex[:16]


def basic_auth_guard(settings: AppSettings) -> Callable[[], Any]:  # pragma: no cover
    """Hook auxiliar para deploy atrás de proxy que define X-Forwarded-For."""

    def check() -> Any:
        if not is_loopback_request():
            raise Forbidden("Acesso restrito.")
        return None

    return check
