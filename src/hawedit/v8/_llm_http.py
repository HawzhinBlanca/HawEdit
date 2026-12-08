"""Shared bounded HTTP JSON transport for V8 LLM clients (Director, Story Editor, Polish)."""

from __future__ import annotations

import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping

from hawedit.http_transport import open_without_redirects

__all__ = [
    "MODEL_PARAM_CACHE",
    "ModelParamCapabilityCache",
    "is_unsupported_param_response",
    "make_bytes_http_transport",
    "make_text_http_transport",
]


class ModelParamCapabilityCache:
    """Thread-safe cache of rejected local-LLM request parameters per ``(endpoint, model)``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._unsupported: dict[tuple[str, str], set[str]] = {}

    @staticmethod
    def _key(endpoint: str, model_id: str) -> tuple[str, str]:
        return (endpoint.strip().rstrip("/").lower(), model_id.strip().lower())

    def is_unsupported(self, endpoint: str, model_id: str, param: str) -> bool:
        key = self._key(endpoint, model_id)
        with self._lock:
            return param in self._unsupported.get(key, ())

    def mark_unsupported(self, endpoint: str, model_id: str, param: str) -> None:
        key = self._key(endpoint, model_id)
        with self._lock:
            self._unsupported.setdefault(key, set()).add(param)

    def clear(self) -> None:
        with self._lock:
            self._unsupported.clear()


MODEL_PARAM_CACHE = ModelParamCapabilityCache()


def is_unsupported_param_response(status: int, body: str, param: str) -> bool:
    """Return True when an OpenAI-compatible/Ollama server rejects ``param`` with HTTP 400/422."""
    if status not in (400, 422):
        return False
    lower = body.lower()
    if param.lower() not in lower:
        return False
    return any(
        marker in lower
        for marker in (
            "unknown",
            "unsupported",
            "unrecognized",
            "invalid",
            "not allowed",
            "extra inputs are not permitted",
            "unexpected",
            "does not support",
        )
    )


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
