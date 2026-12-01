"""Single-worker YouTube imports into Studio's existing private upload store."""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from hawedit.atomic_fs import write_text_atomic
from hawedit.studio_uploads import UploadError, UploadStore
from hawedit.v8.media_settings import media_setting
from hawedit.v8.youtube import resolve_youtube_source, youtube_video_id

_MAX_TRACKED_FAILURES = 16


class YouTubeImports:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active: tuple[Path, str] | None = None
        self.failures: OrderedDict[tuple[Path, str], str] = OrderedDict()

    def request(self, store: UploadStore, url: str, *, start: bool) -> dict[str, Any]:
        video_id = youtube_video_id(url)
        key = (store.root, video_id)
        receipts = store.root / "youtube-imports"
        receipt = receipts / (video_id + ".json")
        with self.lock:
            if self.active == key:
                return {"state": "importing", "video_id": video_id}
            if receipt.is_file():
                try:
                    payload = json.loads(receipt.read_text(encoding="utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("Invalid receipt payload")
                    source_id = payload["source_id"]
                    if not isinstance(source_id, str):
                        raise ValueError("Invalid receipt source_id")
                    return {"state": "ready", "source": store.describe(source_id)}
                except (OSError, KeyError, TypeError, ValueError, UploadError):
                    receipt.unlink(missing_ok=True)
            if not start:
                if key in self.failures:
                    return {"state": "failed", "error": self.failures[key]}
                return {"state": "interrupted"}
            if self.active is not None:
                raise ValueError("Another episode import is running")
            receipts.mkdir(exist_ok=True)
            self.active = key
            self.failures.pop(key, None)
            worker = threading.Thread(target=self._import, args=(store, url, receipt), daemon=True)
            try:
                worker.start()
            except RuntimeError:
                self.active = None
                raise
            return {"state": "importing", "video_id": video_id}

    def _import(self, store: UploadStore, url: str, receipt: Path) -> None:
        key = (store.root, receipt.stem)
        try:
            library = Path(media_setting("youtube_library") or store.root / "youtube-media")
            movie = resolve_youtube_source(url, library)
            size = movie.stat().st_size
            ticket = store.begin(movie.name, size)
            # shortcut: copies from youtube_library into private UploadStore to preserve upload
            # isolation; revisit if 4K archive SSD writes become a bottleneck on a single volume.
            with movie.open("rb") as stream:
                source = store.receive(ticket["upload_id"], stream, size)
            write_text_atomic(receipt, json.dumps({"source_id": source["source_id"]}))
        except Exception as exc:
            with self.lock:
                self.failures[key] = str(exc)
                self.failures.move_to_end(key)
                while len(self.failures) > _MAX_TRACKED_FAILURES:
                    self.failures.popitem(last=False)
        finally:
            with self.lock:
                self.active = None
