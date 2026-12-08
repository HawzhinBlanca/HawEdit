"""Where secrets live, and the panel that puts them there.

    python -m hawedit.credentials

§3 Stage 4 routes through `gemini-2.5-pro` and needs an API key. A key is the one kind of
configuration that is actively dangerous to get slightly wrong, so this module is written
around three refusals rather than around convenience:

**It refuses to write a key to a file git would track.** Before writing anything it asks git
whether the target is ignored, and stops if it is not. `AGENTS.md`'s hard boundary — "never
commit secrets" — is a rule someone has to remember; this is the same rule as a check. A key
in a commit is a key that has to be revoked, and the commit outlives the revocation.

**It refuses to store a key it has not verified.** Google's endpoint answers a bad key with a
clear 400, so there is no reason to accept one on trust and discover it inside a client job.
Validation is a live call, not a regex: a well-formed key that has been revoked looks exactly
like a working one.

**It never prints the key.** Not on success, not in an exception, not in the status line. The
panel shows the last four characters so you can tell two keys apart, and nothing else — an
error message containing a credential is how secrets reach log aggregators.

Reading is layered so CI and a laptop can differ without either being a special case: the
process environment wins, then the owner-only user config file. Nothing here reads a key from
a command-line argument, because arguments are visible in `ps` to every user on the machine.
"""

from __future__ import annotations

import errno
import getpass
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from hawedit.atomic_fs import exclusive_file_lock, is_reparse_point
from hawedit.cli import program_name, use_utf8_streams
from hawedit.http_transport import open_without_redirects
from hawedit.judge import KURDISH_EDITORIAL_JUDGE

__all__ = [
    "ENV_FILE",
    "GEMINI_API_KEY",
    "HF_TOKEN",
    "PEXELS_API_KEY",
    "PIXABAY_API_KEY",
    "TYPESAFE_API_KEY",
    "CredentialError",
    "KeyCheck",
    "credential_status",
    "main",
    "mask",
    "read_credential",
    "restrict_to_owner",
    "validate_gemini_key",
    "validate_hf_token",
    "validate_typesafe_key",
    "write_credential",
]

GEMINI_API_KEY: Final = "GEMINI_API_KEY"

# The gated §7 checkpoint `pyannote/speaker-diarization-community-1` is what this unlocks —
# `BLOCKED.md` #4. Stored beside the Gemini key rather than left to the environment, because
# an environment variable set in one shell is not set in the next one, and the failure it
# produces is a multi-gigabyte download that 401s.
HF_TOKEN: Final = "HF_TOKEN"
PEXELS_API_KEY: Final = "PEXELS_API_KEY"
PIXABAY_API_KEY: Final = "PIXABAY_API_KEY"
TYPESAFE_API_KEY: Final = "TYPESAFE_API_KEY"
REPO_ROOT: Final = Path(__file__).resolve().parents[2]


def _user_config_file() -> Path:
    if os.name == "nt":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "hawedit" / "credentials.env"


ENV_FILE: Final = _user_config_file()

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")

# `O_NOFOLLOW` is POSIX-only, and hawapc01 — the box §6 names, and the one that will hold the
# real key — is Windows. `getattr(os, "O_NOFOLLOW", 0)` alone would make the flag vanish
# there: the code still reads as protected and the protection is gone, which is the worst of
# the three states. So where the kernel cannot give the guarantee, `write_credential`
# reconstructs it in two halves — see the comment at its `os.open` call.
_O_NOFOLLOW: Final = getattr(os, "O_NOFOLLOW", 0)

# The same reasoning one step further: the ACL half of the guarantee below is Windows-only, so
# on a POSIX runner `os.name != "nt"` returns before it and the branch that protects the machine
# holding the real key is never executed by CI. Reading the platform from a module constant lets
# a test reach that branch anywhere, the way `_O_NOFOLLOW` is patched to 0 rather than skipped.
_IS_WINDOWS: Final = os.name == "nt"

# The credential panel is a security boundary, not a general-purpose HTTP client. A model-list
# response is tiny in normal operation, while an unbounded proxy/provider body can consume memory
# before the panel has decided whether a key is safe to store. The detail ceiling also prevents a
# provider-controlled error from becoming an unbounded terminal/log record.
_MAX_KEY_CHECK_RESPONSE_BYTES: Final = 1 * 1024 * 1024
_MAX_KEY_CHECK_DETAIL_CHARS: Final = 512
_MAX_GEMINI_KEY_CHARS: Final = 512


def restrict_to_owner(path: Path) -> None:
    """Narrow `path` so no other local account can read it.

    On POSIX that is `chmod 0600`, and the `0o600` handed to `os.open` already did most of
    it. On Windows every mode bit but read-only is ignored: measured on hawapc01, the file
    lands at `0o666` and inherits whatever the directory grants, so the mode argument is
    decoration and `chmod` corrects nothing. hawapc01 is Windows and is the machine that will
    hold the real key, so the guarantee is rebuilt with the tool Windows has — `icacls`
    dropping inheritance and granting the owner alone — rather than left as a POSIX-only
    promise the docstring still made.

    Raises:
        CredentialError: the file could not be narrowed. A key sitting at inherited
            permissions is not something to warn about and continue past.
    """
    if not _IS_WINDOWS:
        path.chmod(0o600)
        return

    user = getpass.getuser()
    result = subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
        capture_output=True,
        text=True,
        check=False,
        timeout=15.0,
    )
    if result.returncode != 0:
        raise CredentialError(
            f"could not restrict {path} to {user} alone (icacls exited "
            f"{result.returncode}): {result.stderr.strip() or result.stdout.strip()}. "
            f"Refusing to leave a credential at inherited permissions."
        )


class CredentialError(RuntimeError):
    """Raised when a credential cannot be stored or verified safely."""


def mask(secret: str) -> str:
    """A credential rendered so two keys can be told apart and neither can be used."""
    if not secret:
        return "(unset)"
    return f"…{secret[-4:]}" if len(secret) > 4 else "…"


def _parse_env(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _LINE.match(line)
        if match:
            value = match.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[match.group(1)] = value
    return values


def read_credential(name: str = GEMINI_API_KEY, env_file: Path = ENV_FILE) -> str | None:
    """The credential, from the environment first and `.env` second.

    Environment wins so CI can inject a secret without a file, and a shell export can override
    a stale `.env` without editing it. `None` means genuinely absent — never an empty string,
    which would read as "configured, to nothing".
    """
    from_env = os.environ.get(name)
    if from_env and from_env.strip():
        return from_env.strip()
    if env_file.exists():
        value = _parse_env(env_file.read_text(encoding="utf-8")).get(name, "").strip()
        return value or None
    return None


def assert_ignored_by_git(path: Path) -> None:
    """Refuse to treat a git-tracked path as somewhere secrets may go.

    Paths outside any Git working tree cannot be committed and are allowed; paths inside a Git
    working tree must be explicitly ignored by `git check-ignore`.

    Raises:
        CredentialError: git does not ignore `path`, or git cannot say.
    """
    target = path.absolute()
    probe_dir = target.parent
    while not probe_dir.exists() and probe_dir != probe_dir.parent:
        probe_dir = probe_dir.parent
    cwd = probe_dir if probe_dir.exists() else REPO_ROOT
    git_env = {**os.environ, "LC_ALL": "C"}
    try:
        in_repo = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=cwd,
            env=git_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15.0,
        )
    except OSError as exc:  # pragma: no cover - git missing is not a normal state here
        raise CredentialError(f"cannot ask git whether {path} is ignored: {exc}") from exc
    if in_repo.returncode == 128 and "not a git repository" in in_repo.stderr.lower():
        return
    if in_repo.returncode != 0 or in_repo.stdout.strip() != "true":
        raise CredentialError(
            f"{path} is not ignored by git. Storing a credential there risks committing it, "
            f"and a key in a commit outlives its revocation. Add it to .gitignore first."
        )
    try:
        result = subprocess.run(
            ["git", "check-ignore", "-q", str(target)],
            cwd=cwd,
            env=git_env,
            capture_output=True,
            check=False,
            timeout=15.0,
        )
    except OSError as exc:  # pragma: no cover - git missing is not a normal state here
        raise CredentialError(f"cannot ask git whether {path} is ignored: {exc}") from exc
    if result.returncode != 0:
        raise CredentialError(
            f"{path} is not ignored by git. Storing a credential there risks committing it, "
            f"and a key in a commit outlives its revocation. Add it to .gitignore first."
        )


def write_credential(
    name: str,
    value: str,
    env_file: Path = ENV_FILE,
    check_ignored: bool | None = None,
) -> Path:
    """Store one credential in `.env`, leaving any others in place.

    Serializes writes with an exclusive lock file, verifies symlink/reparse-point/inode/hardlink
    identity before reading any existing keys, creates a sibling nonce temp file at mode 0600,
    narrows its permissions via `restrict_to_owner` while empty, writes + fsyncs, and atomically
    replaces `env_file` (never in-place `os.ftruncate(0)`).

    Raises:
        CredentialError: the value is empty, the file is not git-ignored, or safety checks fail.
    """
    if not isinstance(name, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
        raise CredentialError(f"invalid credential name {name!r}: must match ^[A-Z][A-Z0-9_]*$")
    if any(ch in value for ch in ("\r", "\n", "\0")):
        raise CredentialError(
            f"{name} contains newline or NUL control characters and cannot be stored in {env_file}"
        )
    cleaned = value.strip()
    if not cleaned:
        raise CredentialError(f"{name} is empty — that is not a credential, it is a typo")
    # The default lives outside the checkout and cannot be committed. Any caller-selected
    # path keeps the original fail-closed Git check unless it opts out explicitly (tests use
    # that only for isolated temporary files).
    if check_ignored is None:
        check_ignored = env_file != ENV_FILE
    if check_ignored:
        assert_ignored_by_git(env_file)

    env_file.parent.mkdir(parents=True, exist_ok=True)

    prefix = "" if env_file.name.startswith(".") else "."
    lock_path = env_file.with_name(f"{prefix}{env_file.name}.lock")
    with exclusive_file_lock(
        lock_path,
        label="credential store lock",
        error_cls=CredentialError,
        retry_s=0.01,
    ):
        checked: os.stat_result | None = None
        if not _O_NOFOLLOW:
            if env_file.is_symlink():
                raise CredentialError(
                    f"{env_file} is a symbolic link (symlink). git reports whether the *name* is "
                    f"ignored, not where the link points, so writing through it could put the key "
                    f"into a tracked file. Remove the link and try again."
                )
            try:
                checked = os.lstat(env_file)
            except FileNotFoundError:
                checked = None
            else:
                if stat.S_ISLNK(checked.st_mode) or is_reparse_point(checked):
                    raise CredentialError(
                        f"{env_file} is a symbolic link (symlink). git reports whether the *name* "
                        f"is ignored, not where the link points, so writing through it could put "
                        f"the key into a tracked file. Remove the link and try again."
                    )

        existing: dict[str, str] = {}
        opened_identity: tuple[int, int] | None = None
        handle: int | None = None
        try:
            handle = os.open(env_file, os.O_RDONLY | _O_NOFOLLOW)
        except FileNotFoundError:
            handle = None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise CredentialError(
                    f"{env_file} is a symbolic link (symlink). git reports whether the *name* is "
                    f"ignored, not where the link points, so writing through it could put the key "
                    f"into a tracked file. Remove the link and try again."
                ) from exc
            raise CredentialError(f"cannot write {env_file}: {exc}") from exc

        if handle is not None:
            try:
                opened = os.fstat(handle)
                opened_identity = (opened.st_dev, opened.st_ino)
                if not _O_NOFOLLOW:
                    try:
                        after = os.lstat(env_file)
                    except OSError as exc:
                        raise CredentialError(
                            f"{env_file} was replaced between the symlink check and the open. "
                            f"Refusing to write a key into a file whose identity changed "
                            f"underneath the check."
                        ) from exc
                    if (
                        env_file.is_symlink()
                        or stat.S_ISLNK(after.st_mode)
                        or is_reparse_point(after)
                        or opened_identity != (after.st_dev, after.st_ino)
                        or (
                            checked is not None
                            and opened_identity != (checked.st_dev, checked.st_ino)
                        )
                    ):
                        raise CredentialError(
                            f"{env_file} was replaced between the symlink check and the open. "
                            f"Refusing to write a key into a file whose identity changed "
                            f"underneath the check."
                        )
                if not stat.S_ISREG(opened.st_mode):
                    raise CredentialError(f"{env_file} must be a regular file.")
                links = opened.st_nlink
                if links > 1:
                    raise CredentialError(
                        f"{env_file} has {links} hard links — writing to it would also rewrite "
                        f"whatever else shares that inode, which may be a tracked file. Remove "
                        f"the extra link and try again."
                    )
                with os.fdopen(handle, "r", encoding="utf-8") as reader:
                    handle = -1
                    existing = _parse_env(reader.read())
            finally:
                if handle is not None and handle >= 0:
                    os.close(handle)

        existing[name] = cleaned
        body = "# hawedit credentials. Git-ignored. Never commit this file.\n" + "".join(
            f"{key}={val}\n" for key, val in sorted(existing.items())
        )

        staging = env_file.with_name(f"{prefix}{env_file.name}.{uuid.uuid4().hex}.tmp")
        staging_fd: int | None = None
        try:
            try:
                staging_fd = os.open(
                    staging,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
                    0o600,
                )
            except OSError as exc:
                raise CredentialError(f"cannot write {env_file}: {exc}") from exc
            staging_opened = os.fstat(staging_fd)
            if not _O_NOFOLLOW:
                staging_after = os.lstat(staging)
                if (
                    staging.is_symlink()
                    or stat.S_ISLNK(staging_after.st_mode)
                    or is_reparse_point(staging_after)
                    or (staging_opened.st_dev, staging_opened.st_ino)
                    != (staging_after.st_dev, staging_after.st_ino)
                ):
                    raise CredentialError(
                        f"{staging} identity changed during creation; refusing to write credential."
                    )
            # Narrow permissions while staging is still empty, before secret bytes hit disk.
            restrict_to_owner(staging)
            with os.fdopen(staging_fd, "w", encoding="utf-8") as stream:
                staging_fd = -1
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())

            # Re-verify target has not become a symlink or changed identity before replace.
            try:
                pre_replace = os.lstat(env_file)
            except FileNotFoundError:
                pass
            else:
                if (
                    env_file.is_symlink()
                    or stat.S_ISLNK(pre_replace.st_mode)
                    or is_reparse_point(pre_replace)
                ):
                    raise CredentialError(
                        f"{env_file} is a symbolic link (symlink). git reports whether the *name* "
                        f"is ignored, not where the link points, so writing through it could put "
                        f"the key into a tracked file. Remove the link and try again."
                    )
                if opened_identity is None:
                    raise CredentialError(
                        f"{env_file} was replaced between the symlink check and the write. "
                        f"Refusing to overwrite a file whose identity changed underneath the check."
                    )
                if (pre_replace.st_dev, pre_replace.st_ino) != opened_identity:
                    raise CredentialError(
                        f"{env_file} was replaced between the symlink check and the write. "
                        f"Refusing to write a key into a file whose identity changed underneath "
                        f"the check."
                    )
                if pre_replace.st_nlink > 1:
                    raise CredentialError(
                        f"{env_file} has {pre_replace.st_nlink} hard links — writing to it would "
                        f"also rewrite whatever else shares that inode, which may be a tracked "
                        f"file. Remove the extra link and try again."
                    )

            for attempt in range(8):
                try:
                    os.replace(staging, env_file)
                    break
                except PermissionError as exc:
                    if os.name != "nt" or attempt == 7:
                        raise CredentialError(f"cannot write {env_file}: {exc}") from exc
                    time.sleep(0.005 * (attempt + 1))
                except OSError as exc:
                    raise CredentialError(f"cannot write {env_file}: {exc}") from exc
        except BaseException:
            if staging_fd is not None and staging_fd >= 0:
                with suppress(OSError):
                    os.close(staging_fd)
            with suppress(OSError):
                staging.unlink(missing_ok=True)
            raise
    return env_file


@dataclass(frozen=True, slots=True)
class KeyCheck:
    """What a live validation call concluded. `models` is empty unless the key worked."""

    valid: bool
    detail: str
    models: tuple[str, ...] = ()


Transport = Callable[[str, Mapping[str, str]], tuple[int, str]]


def _bounded_key_check_response(stream: object) -> str:
    reader = getattr(stream, "read", None)
    if not callable(reader):
        raise CredentialError("credential validation response has no readable body")
    body: bytes = reader(_MAX_KEY_CHECK_RESPONSE_BYTES + 1)
    if len(body) > _MAX_KEY_CHECK_RESPONSE_BYTES:
        raise CredentialError(
            f"credential validation response exceeded {_MAX_KEY_CHECK_RESPONSE_BYTES} bytes"
        )
    return body.decode("utf-8", "replace")


def _safe_key_check_detail(prefix: str, message: object, key: str) -> str:
    """Bound one untrusted diagnostic and remove the submitted credential from it."""
    raw = message if isinstance(message, str) else type(message).__name__
    # Only this prefix can reach the bounded result. Limiting before normalization avoids a second
    # large allocation when an injected transport returns an already-materialized hostile string.
    sample = raw[: _MAX_KEY_CHECK_DETAIL_CHARS * 4]
    if key:
        sample = sample.replace(key, "[REDACTED]")
    printable = "".join(character if character.isprintable() else " " for character in sample)
    normalized = " ".join(printable.split())
    detail = f"{prefix}{normalized}"
    if len(detail) > _MAX_KEY_CHECK_DETAIL_CHARS:
        detail = detail[: _MAX_KEY_CHECK_DETAIL_CHARS - 1] + "…"
    return detail


def _response_exceeds_limit(body: str) -> bool:
    if len(body) > _MAX_KEY_CHECK_RESPONSE_BYTES:
        return True
    return len(body.encode("utf-8", "replace")) > _MAX_KEY_CHECK_RESPONSE_BYTES


def _is_header_safe_key(key: object) -> bool:
    """Whether `key` can become one bounded HTTP header value without library exceptions."""
    return (
        isinstance(key, str)
        and 0 < len(key) <= _MAX_GEMINI_KEY_CHARS
        and all(0x21 <= ord(character) <= 0x7E for character in key)
    )


def _https_get(url: str, headers: Mapping[str, str] | None = None) -> tuple[int, str]:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, headers=dict(headers or {}))
    try:
        with open_without_redirects(request, timeout=30) as response:
            return response.status, _bounded_key_check_response(response)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, _bounded_key_check_response(exc)
        except CredentialError as oversized:
            return 0, str(oversized)
    except CredentialError as exc:
        return 0, str(exc)
    except OSError as exc:
        return 0, str(exc)


def validate_gemini_key(key: str, transport: Transport = _https_get) -> KeyCheck:
    """Ask Google whether this key works, rather than whether it looks like a key.

    A revoked key and a working key are the same string shape. The only check worth having is
    the one the service performs, and it is cheap: listing models bills nothing.

    Authentication uses Google's API-key header so the credential cannot leak through URL
    logging in clients, proxies, exception traces, or access logs.
    """
    import json

    if not _is_header_safe_key(key):
        return KeyCheck(
            False,
            "key is not a header-safe bounded printable ASCII value; nothing was sent",
        )

    status, body = transport(
        "https://generativelanguage.googleapis.com/v1beta/models", {"x-goog-api-key": key}
    )
    if _response_exceeds_limit(body):
        return KeyCheck(
            False,
            _safe_key_check_detail(
                "could not validate the Gemini key: ",
                f"response exceeded {_MAX_KEY_CHECK_RESPONSE_BYTES} bytes",
                key,
            ),
        )
    if status == 0:
        return KeyCheck(
            False,
            _safe_key_check_detail("could not reach the Gemini API: ", body, key),
        )
    if status != 200:
        try:
            message = json.loads(body)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = body[:200]
        return KeyCheck(
            False,
            _safe_key_check_detail(f"the API rejected this key (HTTP {status}): ", message, key),
        )

    try:
        names = tuple(
            str(model["name"]).removeprefix("models/") for model in json.loads(body)["models"]
        )
    except (ValueError, KeyError, TypeError) as exc:
        return KeyCheck(
            False,
            _safe_key_check_detail("unreadable response from the API: ", exc, key),
        )
    return KeyCheck(True, f"key accepted; {len(names)} model(s) visible", names)


def validate_hf_token(token: str, transport: Transport = _https_get) -> KeyCheck:
    """Ask Hugging Face whether this token works, rather than whether it looks like one.

    Same argument as `validate_gemini_key`: a revoked token and a working token are the same
    string shape, and the difference only shows up several gigabytes into a gated download that
    then 401s. `whoami-v2` is the cheapest call that requires authentication.

    Accepting the licence on the repository page is a *separate* act from holding a valid token,
    and this cannot see it — `BLOCKED.md` #4 stays open until a gated fetch actually succeeds.
    A valid token here means the credential is real, not that Community-1 is downloadable.
    """
    import json

    if not _is_header_safe_key(token):
        return KeyCheck(
            False,
            "token is not a header-safe bounded printable ASCII value; nothing was sent",
        )

    status, body = transport(
        "https://huggingface.co/api/whoami-v2", {"Authorization": f"Bearer {token}"}
    )
    if _response_exceeds_limit(body):
        return KeyCheck(
            False,
            _safe_key_check_detail(
                "could not validate the Hugging Face token: ",
                f"response exceeded {_MAX_KEY_CHECK_RESPONSE_BYTES} bytes",
                token,
            ),
        )
    if status == 0:
        return KeyCheck(
            False,
            _safe_key_check_detail("could not reach Hugging Face: ", body, token),
        )
    if status != 200:
        try:
            message = json.loads(body)["error"]
        except (ValueError, KeyError, TypeError):
            message = body[:200]
        return KeyCheck(
            False,
            _safe_key_check_detail(
                f"Hugging Face rejected this token (HTTP {status}): ", message, token
            ),
        )

    try:
        name = str(json.loads(body)["name"])
    except (ValueError, KeyError, TypeError) as exc:
        return KeyCheck(
            False,
            _safe_key_check_detail("unreadable response from Hugging Face: ", exc, token),
        )
    return KeyCheck(True, f"token accepted for {name}")


def validate_typesafe_key(key: str, transport: Transport = _https_get) -> KeyCheck:
    """Ask TypeSafe AI whether this key works, rather than whether it looks like one."""
    if not _is_header_safe_key(key):
        return KeyCheck(
            False,
            "key is not a header-safe bounded printable ASCII value; nothing was sent",
        )
    status, body = transport(
        "https://api.typesafe.ai/v1/models", {"Authorization": f"Bearer {key}"}
    )
    if _response_exceeds_limit(body):
        return KeyCheck(
            False,
            _safe_key_check_detail(
                "could not validate the TypeSafe key: ",
                f"response exceeded {_MAX_KEY_CHECK_RESPONSE_BYTES} bytes",
                key,
            ),
        )
    if status == 0:
        return KeyCheck(
            False,
            _safe_key_check_detail("could not reach the TypeSafe API: ", body, key),
        )
    if status != 200:
        return KeyCheck(
            False,
            _safe_key_check_detail(
                f"the TypeSafe API rejected this key (HTTP {status}): ", body[:200], key
            ),
        )
    return KeyCheck(True, "TypeSafe key accepted")


# Which provider answers for which credential. A single hard-coded validator would have sent a
# Hugging Face token to Google the first time anyone asked `credential_status` about it.
_VALIDATORS: Final[dict[str, Callable[[str, Transport], KeyCheck]]] = {
    GEMINI_API_KEY: validate_gemini_key,
    HF_TOKEN: validate_hf_token,
    TYPESAFE_API_KEY: validate_typesafe_key,
}


def credential_status(
    name: str = GEMINI_API_KEY,
    env_file: Path = ENV_FILE,
    transport: Transport = _https_get,
) -> tuple[str | None, KeyCheck | None]:
    """The stored credential (masked by the caller) and what a live check says about it."""
    key = read_credential(name, env_file)
    if key is None:
        return None, None
    validate = _VALIDATORS.get(name)
    if validate is None:
        raise CredentialError(f"no validator is registered for {name!r}")
    return key, validate(key, transport)


# --- the panel ----------------------------------------------------------------------------

_PINNED_JUDGE = KURDISH_EDITORIAL_JUDGE


def main(argv: list[str] | None = None) -> int:
    """Interactive panel: show the current key, take a new one, verify it, store it.

    Input is read with `getpass`, so the key is never echoed to the terminal and never lands
    in shell history. There is deliberately no `--key` flag: command-line arguments are
    visible in `ps` to every user on the machine.
    """
    use_utf8_streams()
    import argparse
    from getpass import getpass

    parser = argparse.ArgumentParser(
        prog=program_name("hawedit.credentials"),
        description="Store and verify the Gemini API key §3 Stage 4 routes through.",
    )
    parser.add_argument("--check", action="store_true", help="report status and exit")
    args = parser.parse_args(argv)

    print("hawedit credentials — §3 Stage 4 judge access")
    # "0600" was printed unconditionally, and on Windows it is not what the file gets — the mode
    # argument carries only the read-only bit there and `restrict_to_owner` rewrites the ACL
    # instead. A status line that names the wrong mechanism is a small lie in the one panel whose
    # job is telling you where your secret is and how it is protected.
    protection = "chmod 0600" if os.name != "nt" else "ACL: owner only"
    print(f"store: {ENV_FILE}  (user config, {protection})\n")

    key, check = credential_status()
    if key is None:
        print(f"{GEMINI_API_KEY}: not set")
    else:
        source = "environment" if os.environ.get(GEMINI_API_KEY) else "user config"
        print(f"{GEMINI_API_KEY}: {mask(key)}  (from {source})")
        if check is not None:
            print(f"  {'✓' if check.valid else '✗'} {check.detail}")
            if check.valid:
                pinned = _PINNED_JUDGE in check.models
                state = "available" if pinned else "NOT visible to this key — §7 pins it"
                print(f"  {'✓' if pinned else '✗'} {_PINNED_JUDGE} {state}")

    if args.check:
        return 0 if (check is not None and check.valid) else 1

    print(
        "\nPaste a key from https://aistudio.google.com/apikey — input is hidden, and blank "
        "keeps the current one."
    )
    try:
        entered = getpass("GEMINI_API_KEY: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nno change")
        return 1
    if not entered:
        print("no change")
        return 0 if (check is not None and check.valid) else 1

    print("verifying with Google…")
    verified = validate_gemini_key(entered)
    if not verified.valid:
        # Not stored. A key that does not work is worse than no key: it turns a clear "not
        # configured" into a failure inside the first client job.
        print(f"✗ {verified.detail}\nnothing was written.", file=sys.stderr)
        return 1

    try:
        path = write_credential(GEMINI_API_KEY, entered)
    except CredentialError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 2

    print(f"✓ {verified.detail}")
    print(f"✓ stored {mask(entered)} in {path}")
    if _PINNED_JUDGE not in verified.models:
        print(
            f"⚠ {_PINNED_JUDGE} is not visible to this key. §7 pins it and the registry will "
            f"refuse anything else — check the key's project has the model enabled."
        )
    print(
        "\n§3 Stage 4 can now route. Still required before the first client job: the §3 "
        "governance answer on zero-data-retention (BLOCKED.md #3) — full-transcript discovery "
        "sends 100% of every transcript to Google."
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
