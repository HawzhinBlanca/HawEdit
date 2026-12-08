"""Publish an approved private reel using Meta's Facebook Login for Business upload flow."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import time
import zipfile
from argparse import ArgumentParser
from collections.abc import Mapping
from contextlib import closing
from http.client import HTTPSConnection
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlencode

from hawedit.v8.team_review import ReviewStore

_MAX_META_RESPONSE_BYTES = 256 * 1024
_MAX_POST_TEXT_BYTES = 64 * 1024
_DEFAULT_STALE_LEASE_S = 1800.0


class InstagramError(ValueError):
    """Raised when Meta Graph/upload responses or publish state fail validation."""


def _read_bounded_post_caption(archive: zipfile.ZipFile) -> str:
    info = archive.getinfo("post.txt")
    if info.file_size > _MAX_POST_TEXT_BYTES:
        raise ValueError(f"post.txt exceeds {_MAX_POST_TEXT_BYTES} bytes")
    with archive.open(info) as stream:
        raw = stream.read(_MAX_POST_TEXT_BYTES + 1)
    if len(raw) > _MAX_POST_TEXT_BYTES:
        raise ValueError(f"post.txt exceeds {_MAX_POST_TEXT_BYTES} bytes")
    return raw.decode("utf-8").strip()


class InstagramClient:
    def __init__(self, token: str):
        self.token = token

    def call(
        self,
        host: str,
        method: str,
        route: str,
        body: bytes | IO[bytes] | None,
        headers: Mapping[str, str],
    ) -> dict[str, Any]:
        conn = HTTPSConnection(host, timeout=120)
        try:
            conn.request(method, route, body=body, headers=dict(headers))
            result = conn.getresponse()
            raw = result.read(_MAX_META_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_META_RESPONSE_BYTES:
                raise InstagramError(
                    f"Meta response exceeded {_MAX_META_RESPONSE_BYTES} bytes on "
                    f"{method} {route.split('?')[0]}"
                )
            if not (200 <= result.status < 300):
                raise InstagramError(
                    f"Meta returned HTTP {result.status} on {method} {route.split('?')[0]}"
                )
            try:
                payload = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                raise InstagramError(
                    f"Meta returned HTTP {result.status} non-JSON on {method} {route.split('?')[0]}"
                ) from exc
            if not isinstance(payload, dict):
                raise InstagramError(
                    f"Meta returned HTTP {result.status} on {method} {route.split('?')[0]}"
                )
            return payload
        finally:
            conn.close()

    def graph(self, route: str, fields: dict[str, str] | None = None) -> dict[str, Any]:
        return self.call(
            "graph.facebook.com",
            "POST" if fields is not None else "GET",
            "/v27.0/" + route,
            urlencode(fields).encode() if fields is not None else None,
            {
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )

    def upload(self, container: str, movie: IO[bytes], size: int) -> None:
        result = self.call(
            "rupload.facebook.com",
            "POST",
            "/ig-api-upload/v27.0/" + container,
            movie,
            {
                "Authorization": "OAuth " + self.token,
                "offset": "0",
                "file_size": str(size),
                "Content-Length": str(size),
                "Content-Type": "application/octet-stream",
            },
        )
        if result.get("success") is not True:
            raise ValueError("Instagram did not confirm upload")


def publish_approved(
    store: ReviewStore,
    package: Path,
    account: str,
    api: InstagramClient,
    *,
    stale_lease_s: float = _DEFAULT_STALE_LEASE_S,
) -> str:
    if not re.fullmatch(r"[0-9]+", account):
        raise ValueError("Supply the Instagram professional account ID")
    if isinstance(stale_lease_s, bool) or not math.isfinite(stale_lease_s) or stale_lease_s < 0:
        raise ValueError("stale_lease_s must be a non-negative finite number")
    with package.open("rb") as stream, tempfile.TemporaryFile() as snapshot:
        digest = hashlib.sha256()
        while block := stream.read(1024 * 1024):
            snapshot.write(block)
            digest.update(block)
        bundle = digest.hexdigest()
        if not store.approved(bundle):
            raise ValueError("This exact package requires editorial approval")
        with (
            closing(sqlite3.connect(store.db, timeout=10)) as db,
            zipfile.ZipFile(snapshot) as archive,
        ):
            now = time.time()
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS instagram(
                bundle TEXT, account TEXT, container TEXT, phase TEXT, receipt TEXT,
                phase_updated_at REAL DEFAULT 0.0,
                PRIMARY KEY(bundle,account))""")
            cols = {r[1] for r in db.execute("PRAGMA table_info(instagram)").fetchall()}
            if "phase_updated_at" not in cols:
                db.execute("ALTER TABLE instagram ADD COLUMN phase_updated_at REAL DEFAULT 0.0")
            row = db.execute(
                "SELECT container,phase,receipt,COALESCE(phase_updated_at, 0.0) "
                "FROM instagram WHERE bundle=? AND account=?",
                (bundle, account),
            ).fetchone()
            need_create = False
            create_lease_ts = 0.0
            container = ""
            if row is None:
                create_lease_ts = now
                db.execute(
                    "INSERT INTO instagram(bundle,account,container,phase,receipt,phase_updated_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (bundle, account, "", "creating", "", create_lease_ts),
                )
                db.commit()
                need_create = True
            else:
                container, phase, receipt, updated_at = row
                if phase == "published":
                    db.commit()
                    return str(receipt)
                if phase == "creating":
                    if (now - float(updated_at)) < stale_lease_s:
                        db.commit()
                        raise ValueError("Instagram container creation already in progress")
                    create_lease_ts = max(now, float(updated_at) + 1e-6)
                    db.execute(
                        "UPDATE instagram SET container='', phase='creating', phase_updated_at=? "
                        "WHERE bundle=? AND account=? AND phase='creating'",
                        (create_lease_ts, bundle, account),
                    )
                    db.commit()
                    need_create = True
                else:
                    db.commit()
            if need_create:
                try:
                    caption = _read_bounded_post_caption(archive)
                    resp = api.graph(
                        account + "/media",
                        {
                            "media_type": "REELS",
                            "upload_type": "resumable",
                            "caption": caption,
                            "thumb_offset": "600",
                        },
                    )
                    container = str(resp.get("id", ""))
                    if not container or not container.isascii() or not container.isdecimal():
                        raise ValueError("Invalid Instagram container response")
                except Exception:
                    db.execute(
                        "DELETE FROM instagram WHERE bundle=? AND account=? "
                        "AND phase='creating' AND phase_updated_at=?",
                        (bundle, account, create_lease_ts),
                    )
                    db.commit()
                    raise
                promoted = db.execute(
                    "UPDATE instagram SET container=?, phase='new', phase_updated_at=? "
                    "WHERE bundle=? AND account=? AND phase='creating' AND phase_updated_at=?",
                    (container, time.time(), bundle, account, create_lease_ts),
                ).rowcount
                db.commit()
                if not promoted:
                    raise InstagramError("Instagram lease was superseded")
            # Serialize upload attempts without holding a SQLite write lock across network I/O.
            now = time.time()
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT container, phase, receipt, COALESCE(phase_updated_at, 0.0) "
                "FROM instagram WHERE bundle=? AND account=?",
                (bundle, account),
            ).fetchone()
            if row is None:
                db.commit()
                raise InstagramError("Instagram publish state was reset concurrently; retry")
            container, phase, receipt, updated_at = row
            if phase == "published":
                db.commit()
                return str(receipt)
            if phase == "creating":
                db.commit()
                raise ValueError("Instagram container creation already in progress")
            stale_uploading = phase == "uploading" and (now - float(updated_at)) >= stale_lease_s
            if phase == "uploading" and not stale_uploading:
                db.commit()
                raise ValueError("Instagram upload already in progress for this container")
            should_upload = phase == "new"
            upload_lease_ts = 0.0
            if should_upload or stale_uploading:
                upload_lease_ts = max(now, float(updated_at) + 1e-6)
                db.execute(
                    "UPDATE instagram SET phase='uploading', phase_updated_at=? "
                    "WHERE bundle=? AND account=? AND phase=?",
                    (upload_lease_ts, bundle, account, phase),
                )
            db.commit()
            if stale_uploading:
                if not container:
                    db.execute(
                        "DELETE FROM instagram WHERE bundle=? AND account=? "
                        "AND phase='uploading' AND phase_updated_at=?",
                        (bundle, account, upload_lease_ts),
                    )
                    db.commit()
                    raise ValueError("Stale Instagram upload missing container ID")
                try:
                    recovered_status = api.graph(container + "?fields=status_code").get(
                        "status_code"
                    )
                except Exception:
                    db.execute(
                        "UPDATE instagram SET phase_updated_at=? "
                        "WHERE bundle=? AND account=? "
                        "AND phase='uploading' AND phase_updated_at=?",
                        (float(updated_at), bundle, account, upload_lease_ts),
                    )
                    db.commit()
                    raise
                if recovered_status in {"PUBLISHED", "FINISHED", "IN_PROGRESS"}:
                    promoted = db.execute(
                        "UPDATE instagram SET phase='uploaded', phase_updated_at=? "
                        "WHERE bundle=? AND account=? "
                        "AND phase='uploading' AND phase_updated_at=?",
                        (time.time(), bundle, account, upload_lease_ts),
                    ).rowcount
                    db.commit()
                    if not promoted:
                        raise InstagramError("Instagram lease was superseded")
                    should_upload = False
                elif recovered_status in {"EXPIRED", "ERROR"}:
                    db.execute(
                        "DELETE FROM instagram WHERE bundle=? AND account=? "
                        "AND phase='uploading' AND phase_updated_at=?",
                        (bundle, account, upload_lease_ts),
                    )
                    db.commit()
                    raise InstagramError(
                        f"Instagram container {container} has status {recovered_status!r}"
                    )
                else:
                    should_upload = True
            if should_upload:
                try:
                    member = archive.getinfo("reel.mp4")
                    with archive.open(member) as movie:
                        api.upload(container, movie, member.file_size)
                except Exception:
                    db.execute(
                        "UPDATE instagram SET phase='new', phase_updated_at=? "
                        "WHERE bundle=? AND account=? "
                        "AND phase='uploading' AND phase_updated_at=?",
                        (time.time(), bundle, account, upload_lease_ts),
                    )
                    db.commit()
                    raise
                promoted = db.execute(
                    "UPDATE instagram SET phase='uploaded', phase_updated_at=? "
                    "WHERE bundle=? AND account=? AND phase='uploading' AND phase_updated_at=?",
                    (time.time(), bundle, account, upload_lease_ts),
                ).rowcount
                db.commit()
                if not promoted:
                    raise InstagramError("Instagram lease was superseded")
            for attempt in range(6):
                status = api.graph(container + "?fields=status_code").get("status_code")
                if status == "PUBLISHED":
                    receipt = "Published container " + container
                    db.execute(
                        "UPDATE instagram SET phase='published', phase_updated_at=?,"
                        "receipt=CASE WHEN receipt='' THEN ? ELSE receipt END "
                        "WHERE bundle=? AND account=?",
                        (time.time(), receipt, bundle, account),
                    )
                    db.commit()
                    return str(
                        db.execute(
                            "SELECT receipt FROM instagram WHERE bundle=? AND account=?",
                            (bundle, account),
                        ).fetchone()[0]
                    )
                if status == "FINISHED":
                    break
                if status in {"ERROR", "EXPIRED"}:
                    db.execute(
                        "DELETE FROM instagram WHERE bundle=? AND account=? "
                        "AND container=? AND phase!='published'",
                        (bundle, account, container),
                    )
                    db.commit()
                    raise InstagramError(f"Instagram container {container} has status {status!r}")
                if status != "IN_PROGRESS" or attempt == 5:
                    raise ValueError(f"Instagram container {container} has status {status!r}")
                time.sleep(10)
            db.execute("BEGIN IMMEDIATE")
            decision = db.execute(
                "SELECT decision FROM decisions WHERE bundle=?", (bundle,)
            ).fetchone()
            if decision != ("approve",):
                db.rollback()
                raise ValueError("Editorial approval has been withdrawn")
            changed = db.execute(
                "UPDATE instagram SET phase='publishing', phase_updated_at=? "
                "WHERE bundle=? AND account=? AND phase='uploaded'",
                (time.time(), bundle, account),
            ).rowcount
            db.commit()
            if not changed:
                raise ValueError(
                    "Publish already requested; check this container again for its result"
                )
            result = api.graph(account + "/media_publish", {"creation_id": container})
            media_id = str(result.get("id", ""))
            if not media_id or not media_id.isascii() or not media_id.isdecimal():
                raise ValueError("Invalid Instagram publish response")
            db.execute(
                "UPDATE instagram SET phase='published', receipt=?, phase_updated_at=? "
                "WHERE bundle=? AND account=?",
                (media_id, time.time(), bundle, account),
            )
            db.commit()
            return media_id


def instagram_cli(argv: list[str]) -> int:
    parser = ArgumentParser(prog="hawedit.v8 publish-instagram")
    parser.add_argument("package", type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--account", required=True)
    args = parser.parse_args(argv)
    token = os.environ.get("HAWEDIT_META_ACCESS_TOKEN")
    if not token:
        parser.error("Set HAWEDIT_META_ACCESS_TOKEN for the selected professional account")
    print(
        publish_approved(
            ReviewStore(args.state), args.package, args.account, InstagramClient(token)
        )
    )
    return 0
