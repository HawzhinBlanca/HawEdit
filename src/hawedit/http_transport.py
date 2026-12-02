"""Authenticated HTTP transport that never follows a redirect.

Python's default redirect handler copies request headers to the target. That behavior is convenient
for ordinary GETs and unsafe for API keys or bearer tokens. HawEdit's authenticated cloud calls use
this boundary so a provider/proxy redirect becomes an HTTP 3xx refusal at the original origin.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import Any, Final, TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

__all__ = [
    "TRANSIENT_HTTP_STATUSES",
    "call_with_transient_retry",
    "is_transient_transport_error",
    "open_without_redirects",
    "read_bounded_response",
]

_T = TypeVar("_T")

TRANSIENT_HTTP_STATUSES: Final[frozenset[int]] = frozenset({429, 502, 503, 504})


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
