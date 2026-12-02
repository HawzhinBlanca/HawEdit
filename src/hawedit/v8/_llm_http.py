"""Shared bounded HTTP JSON transport for V8 LLM clients (Director, Story Editor, Polish)."""

from __future__ import annotations

import urllib.error
import urllib.request
from collections.abc import Callable, Mapping

from hawedit.http_transport import open_without_redirects

__all__ = ["make_bytes_http_transport", "make_text_http_transport"]


def make_bytes_http_transport(
    timeout_s: float,
    *,
    max_response_bytes: int,
    error_cls: type[Exception],
    label: str,
    max_error_bytes: int = 65_536,
    raise_on_network_error: bool = False,
) -> Callable[[str, bytes | None, Mapping[str, str]], tuple[int, bytes]]:
    """Build a redirect-blocking bounded HTTP transport returning ``(status, bytes)``."""

    def _send(
        url: str,
        body: bytes | None,
        headers: Mapping[str, str],
    ) -> tuple[int, bytes]:
        req_headers = dict(headers)
        if body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(
            url,
            data=body,
            headers=req_headers,
            method="POST" if body is not None else "GET",
        )
        try:
            with open_without_redirects(req, timeout=timeout_s) as resp:
                raw = resp.read(max_response_bytes + 1)
                if len(raw) > max_response_bytes:
                    raise error_cls(
                        f"{label} response from {url} exceeded {max_response_bytes} bytes"
                    )
                return int(resp.status), raw
        except urllib.error.HTTPError as exc:
            try:
                with exc:
                    err_raw = exc.read(max_error_bytes + 1)[:max_error_bytes]
            except OSError:
                err_raw = b""
            return int(exc.code), err_raw
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if raise_on_network_error:
                raise error_cls(f"Transport error calling {url}: {exc}") from exc
            return 0, str(exc).encode("utf-8", errors="replace")

    return _send


def make_text_http_transport(
    timeout_s: float,
    *,
    max_response_bytes: int,
    error_cls: type[Exception],
    label: str,
    max_error_bytes: int = 16_384,
    raise_on_network_error: bool = False,
) -> Callable[[str, bytes | None, Mapping[str, str]], tuple[int, str]]:
    """Build a redirect-blocking bounded HTTP transport returning ``(status, text)``."""
    raw_tx = make_bytes_http_transport(
        timeout_s,
        max_response_bytes=max_response_bytes,
        error_cls=error_cls,
        label=label,
        max_error_bytes=max_error_bytes,
        raise_on_network_error=raise_on_network_error,
    )

    def _send(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        status, payload = raw_tx(url, body, headers)
        return status, payload.decode("utf-8", errors="replace")

    return _send
