"""Cloud failover proxy helpers (Hopscotch / OpenRouter)."""

from __future__ import annotations

import http.client
import json
import ssl
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass

from .config import ArbiterConfig

RETRYABLE_CLOUD_STATUSES: frozenset[int] = frozenset({402, 429, 500, 502, 503, 504})

_HOP_BY_HOP_HEADERS: frozenset[str] = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)


@dataclass(frozen=True)
class CloudBackend:
    """Resolved cloud provider target."""

    name: str
    base_url: str
    api_key: str
    model: str
    user_agent: str | None = None


class CloudFallbackError(RuntimeError):
    """Raised when all configured cloud backends fail or return retryable errors."""

    def __init__(self, errors: list[tuple[str, str]]) -> None:
        self.errors = errors
        detail = "; ".join(f"{name}: {reason}" for name, reason in errors)
        super().__init__(detail or "No cloud backends available")


def configured_cloud_backends(cfg: ArbiterConfig) -> list[CloudBackend]:
    """Return ordered list of cloud backends with non-empty API keys."""
    registry = {
        "hopscotch": CloudBackend(
            name="hopscotch",
            base_url=cfg.hopscotch_base_url,
            api_key=cfg.hopscotch_api_key,
            model=cfg.hopscotch_fallback_model,
            user_agent=cfg.hopscotch_user_agent or "curl/8.7.1",
        ),
        "openrouter": CloudBackend(
            name="openrouter",
            base_url=cfg.openrouter_base_url,
            api_key=cfg.openrouter_api_key,
            model=cfg.openrouter_fallback_model,
            user_agent=None,
        ),
    }
    backends: list[CloudBackend] = []
    seen: set[str] = set()
    for raw_name in cfg.cloud_fallback_order:
        name = raw_name.strip().lower()
        if not name or name in seen:
            continue
        seen.add(name)
        candidate = registry.get(name)
        if candidate and candidate.api_key and candidate.base_url:
            backends.append(candidate)
    return backends


def rewrite_model_in_body(body: bytes, target_model: str) -> bytes:
    """Rewrite the JSON request body's 'model' field to target_model."""
    if not body:
        return body
    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception:
        return body
    if not isinstance(parsed, dict):
        return body
    parsed["model"] = target_model
    return json.dumps(parsed).encode("utf-8")


def build_upstream_path(base_path: str, req_path: str) -> str:
    """Join base_url path with incoming request path without duplicating /v1."""
    parsed_req = urllib.parse.urlsplit(req_path)
    clean_base = base_path.rstrip("/")
    clean_req = parsed_req.path or "/"
    if not clean_req.startswith("/"):
        clean_req = f"/{clean_req}"
    if clean_base.endswith("/v1") and (clean_req == "/v1" or clean_req.startswith("/v1/")):
        clean_req = clean_req[len("/v1") :]
    joined = f"{clean_base}{clean_req}" or "/"
    if not joined.startswith("/"):
        joined = f"/{joined}"
    if parsed_req.query:
        return f"{joined}?{parsed_req.query}"
    return joined


def _build_forward_headers(
    incoming_headers: Mapping[str, str],
    backend: CloudBackend,
    body_len: int,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in incoming_headers.items():
        kl = k.lower()
        if kl in _HOP_BY_HOP_HEADERS or kl in (
            "host",
            "content-length",
            "authorization",
            "accept-encoding",
        ):
            continue
        if backend.user_agent and kl == "user-agent":
            continue
        headers[k] = v

    headers["Authorization"] = f"Bearer {backend.api_key}"
    headers["Connection"] = "close"
    if backend.user_agent:
        headers["User-Agent"] = backend.user_agent
    if body_len > 0:
        headers["Content-Length"] = str(body_len)
    return headers


def _open_connection(
    parsed_url: urllib.parse.SplitResult,
    timeout: float,
) -> http.client.HTTPConnection:
    scheme = parsed_url.scheme.lower()
    host = parsed_url.hostname
    if not host:
        raise ValueError(f"Invalid cloud base URL: {parsed_url.geturl()}")
    if scheme == "https":
        port = parsed_url.port or 443
        return http.client.HTTPSConnection(
            host,
            port,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
    if scheme == "http":
        port = parsed_url.port or 80
        return http.client.HTTPConnection(host, port, timeout=timeout)
    raise ValueError(f"Unsupported cloud URL scheme: {scheme}")


def open_cloud_stream(
    cfg: ArbiterConfig,
    backends: list[CloudBackend],
    path: str,
    body: bytes,
    incoming_headers: Mapping[str, str],
) -> tuple[CloudBackend, http.client.HTTPConnection, http.client.HTTPResponse]:
    """Try configured cloud backends in order and return the first live stream."""
    if not backends:
        raise CloudFallbackError([("cloud", "No configured cloud backends with API keys")])

    errors: list[tuple[str, str]] = []
    for backend in backends:
        parsed = urllib.parse.urlsplit(backend.base_url)
        upstream_path = build_upstream_path(parsed.path, path)
        rewritten_body = rewrite_model_in_body(body, backend.model)
        headers = _build_forward_headers(incoming_headers, backend, len(rewritten_body))

        conn: http.client.HTTPConnection | None = None
        try:
            conn = _open_connection(parsed, cfg.cloud_timeout_sec)
            conn.request(
                "POST",
                upstream_path,
                body=rewritten_body if rewritten_body else None,
                headers=headers,
            )
            resp = conn.getresponse()
            if resp.status in RETRYABLE_CLOUD_STATUSES:
                snippet = resp.read(512).decode("utf-8", errors="replace").strip()
                conn.close()
                detail = f"HTTP {resp.status}"
                if snippet:
                    detail = f"{detail} ({snippet})"
                errors.append((backend.name, detail))
                continue
            return backend, conn, resp
        except (OSError, http.client.HTTPException, TimeoutError, ssl.SSLError, ValueError) as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            errors.append((backend.name, f"{type(exc).__name__}: {exc}"))

    raise CloudFallbackError(errors)
