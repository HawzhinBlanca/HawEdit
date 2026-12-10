"""Authenticated HTTP transport that never follows a redirect.

Python's default redirect handler copies request headers to the target. That behavior is convenient
for ordinary GETs and unsafe for API keys or bearer tokens. HawEdit's authenticated cloud calls use
this boundary so a provider/proxy redirect becomes an HTTP 3xx refusal at the original origin.
"""

from __future__ import annotations

import ipaddress
import re
import time
from collections.abc import Callable, Sequence
from typing import Any, Final, TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

__all__ = [
    "TRANSIENT_HTTP_STATUSES",
    "call_with_transient_retry",
    "is_loopback_host",
    "is_transient_transport_error",
    "open_without_redirects",
    "read_bounded_response",
    "validate_local_endpoint_url",
    "validate_model_id",
]

_T = TypeVar("_T")

TRANSIENT_HTTP_STATUSES: Final[frozenset[int]] = frozenset({429, 502, 503, 504})
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})
_MODEL_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_NUMERIC_IP_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")


def is_loopback_host(hostname: str | None) -> bool:
    """Return True iff ``hostname`` refers strictly to the local loopback interface."""
    if not hostname:
        return False
    return hostname.strip().lower().strip("[]") in _LOOPBACK_HOSTS


def _is_disallowed_ip_host(hostname: str) -> bool:
    """Return True for private/link-local/reserved/loopback-alias or obfuscated numeric IP hosts."""
    host = hostname.strip().lower().strip("[]").rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        return bool(labels) and all(bool(_NUMERIC_IP_LABEL_RE.fullmatch(lbl)) for lbl in labels)
    candidates: tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...] = (
        (addr, addr.ipv4_mapped)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None
        else (addr,)
    )
    return any(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
        for ip in candidates
    )


def validate_local_endpoint_url(
    raw_url: str,
    *,
    label: str = "endpoint",
    require_loopback: bool = False,
) -> str:
    """Validate an OpenAI/ASR local-or-HTTPS endpoint URL and strip trailing slashes.

    Refuses non-http(s) schemes, embedded credentials, fragments, control characters, and
    cleartext ``http://`` to any non-loopback host (even without an API key, because Kurdish
    transcripts, audio, and video frames must not cross networks unencrypted).
    """
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError(f"{label} base_url must be a valid http(s) URL, got {raw_url!r}")
    cleaned = raw_url.strip()
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{label} base_url contains invalid whitespace or control chars")
    if "#" in cleaned:
        raise ValueError(f"{label} base_url must not contain a URL fragment: {raw_url!r}")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"{label} base_url must be a valid http(s) URL, got {raw_url!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{label} base_url has an invalid port: {raw_url!r}") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(f"{label} base_url has an invalid port: {raw_url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label} base_url must not embed credentials: {raw_url!r}")
    if parsed.query or parsed.params:
        raise ValueError(f"{label} base_url must not contain query or path params: {raw_url!r}")
    loopback = is_loopback_host(parsed.hostname)
    if parsed.scheme == "http" and not loopback:
        raise ValueError(f"{label} requires https:// for non-loopback hosts: {raw_url!r}")
    if require_loopback and not loopback:
        raise ValueError(f"{label} requires a loopback endpoint for confidential footage")
    if not loopback and _is_disallowed_ip_host(parsed.hostname):
        raise ValueError(
            f"{label} refuses private, link-local, loopback-alias, or obfuscated IP host: "
            f"{raw_url!r}"
        )
    return cleaned.rstrip("/")


def validate_model_id(model_id: str, *, label: str = "model_id") -> str:
    """Validate a provider model identifier against path/query injection."""
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError(f"{label} must be a non-empty string")
    cleaned = model_id.strip()
    if not _MODEL_ID_RE.fullmatch(cleaned):
        raise ValueError(f"{label} contains invalid characters: {model_id!r}")
    return cleaned


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


_NO_REDIRECT_OPENER: Final = build_opener(_RejectRedirects())
_LOOPBACK_NO_REDIRECT_OPENER: Final = build_opener(ProxyHandler({}), _RejectRedirects())


def open_without_redirects(request: Request, *, timeout: float) -> Any:
    """Open `request` without ever contacting a redirect target."""
    parsed = urlsplit(request.full_url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme {scheme!r}; only http and https are allowed")
    opener = (
        _LOOPBACK_NO_REDIRECT_OPENER if is_loopback_host(parsed.hostname) else _NO_REDIRECT_OPENER
    )
    return opener.open(request, timeout=timeout)


def read_bounded_response(
    request: Request,
    *,
    timeout: float,
    max_bytes: int,
    error_cls: type[Exception] = ValueError,
    error_message: str = "HTTP response exceeds byte bound",
) -> bytes:
    """Fetch `request` without following redirects and refuse responses larger than `max_bytes`."""
    with open_without_redirects(request, timeout=timeout) as response:
        data: bytes = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise error_cls(error_message)
    return data


def is_transient_transport_error(exc: BaseException) -> bool:
    """Return True for transient network/socket errors or HTTP 429/502/503/504."""
    if isinstance(exc, HTTPError):
        return int(exc.code) in TRANSIENT_HTTP_STATUSES
    return isinstance(exc, URLError | TimeoutError | ConnectionError | OSError)


def call_with_transient_retry(
    fn: Callable[[], _T],
    *,
    is_retryable_result: Callable[[_T], bool] | None = None,
    is_retryable_exc: Callable[[Exception], bool] | None = None,
    max_attempts: int = 3,
    backoff_s: Sequence[float] = (1.5, 4.0),
    sleep_fn: Callable[[float], Any] = time.sleep,
) -> _T:
    """Call ``fn()`` up to ``max_attempts`` times on retryable results or transient exceptions."""
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError(f"max_attempts must be an int >= 1, got {max_attempts!r}")
    exc_pred = is_retryable_exc if is_retryable_exc is not None else is_transient_transport_error
    for attempt in range(max_attempts):
        try:
            result = fn()
        except Exception as exc:
            if attempt + 1 >= max_attempts or not exc_pred(exc):
                raise
        else:
            if (
                attempt + 1 >= max_attempts
                or is_retryable_result is None
                or not is_retryable_result(result)
            ):
                return result
        if backoff_s:
            delay = float(backoff_s[min(attempt, len(backoff_s) - 1)])
            if delay > 0.0:
                sleep_fn(delay)
    raise AssertionError("unreachable")  # pragma: no cover
