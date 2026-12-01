"""Authenticated HTTP transport that never follows a redirect.

Python's default redirect handler copies request headers to the target. That behavior is convenient
for ordinary GETs and unsafe for API keys or bearer tokens. HawEdit's authenticated cloud calls use
this boundary so a provider/proxy redirect becomes an HTTP 3xx refusal at the original origin.
"""

from __future__ import annotations

from typing import Any, Final
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

__all__ = ["open_without_redirects", "read_bounded_response"]


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


_NO_REDIRECT_OPENER: Final = build_opener(_RejectRedirects())


def open_without_redirects(request: Request, *, timeout: float) -> Any:
    """Open `request` without ever contacting a redirect target."""
    scheme = urlsplit(request.full_url).scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme {scheme!r}; only http and https are allowed")
    return _NO_REDIRECT_OPENER.open(request, timeout=timeout)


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
