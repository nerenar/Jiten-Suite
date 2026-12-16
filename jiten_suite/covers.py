"""Atomic file writing and shared local disk cache for Jiten cover thumbnails."""

from __future__ import annotations

import base64
import hashlib
import os
import tempfile
import threading

MIME_BY_EXT = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".gif": "image/gif",
}
EXT_BY_MIME = {v: k for k, v in MIME_BY_EXT.items()}
MAX_CACHED_COVERS = 400


def write_atomic(path: str, data: bytes) -> None:
    """Writes bytes to path via a temp file in the same directory and os.replace."""
    folder = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".jiten-", suffix=".tmp", dir=folder)
    handle = None
    try:
        handle = os.fdopen(fd, "wb")
        with handle:
            handle.write(data)
            handle.flush()
        os.replace(tmp_path, path)
    except Exception:
        if handle is None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


class CoverCache:
    """Shared local disk cache for small deck cover thumbnails (used by Coverage and Importer)."""

    def __init__(self, covers_dir: str, max_files: int = MAX_CACHED_COVERS):
        self.covers_dir = covers_dir
        self.max_files = max_files
        self._lock = threading.Lock()

    @staticmethod
    def _digest(url: str) -> str:
        return hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]

    def _find_path(self, url: str) -> tuple[str, str] | None:
        digest = self._digest(url)
        for ext, mime in MIME_BY_EXT.items():
            candidate = os.path.join(self.covers_dir, digest + ext)
            if os.path.isfile(candidate):
                return candidate, mime
        return None

    def _read_locked(self, url: str) -> tuple[bytes, str] | None:
        hit = self._find_path(url)
        if hit is None:
            return None
        path, mime = hit
        try:
            os.utime(path, None)
        except OSError:
            pass
        try:
            with open(path, "rb") as handle:
                raw = handle.read()
        except OSError:
            return None
        return (raw, mime) if raw else None

    def has(self, url: str) -> bool:
        with self._lock:
            return self._find_path(url) is not None

    def get_bytes(self, url: str) -> bytes | None:
        with self._lock:
            found = self._read_locked(url)
        return found[0] if found is not None else None

    def get_data_uri(self, url: str) -> str | None:
        with self._lock:
            found = self._read_locked(url)
        if found is None:
            return None
        raw, mime = found
        encoded = base64.b64encode(raw).decode("ascii")
        return f"data:{mime};base64,{encoded}"

    def put(self, url: str, data: bytes, mime: str) -> None:
        ext = EXT_BY_MIME.get(mime)
        if not ext or not data:
            return
        digest = self._digest(url)
        path = os.path.join(self.covers_dir, digest + ext)
        with self._lock:
            write_atomic(path, data)
            for other_ext in MIME_BY_EXT:
                if other_ext == ext:
                    continue
                stale = os.path.join(self.covers_dir, digest + other_ext)
                if os.path.isfile(stale):
                    try:
                        os.unlink(stale)
                    except OSError:
                        pass
            self._prune()

    def clear(self) -> int:
        """Removes all cached cover image files and returns how many were deleted."""
        removed = 0
        with self._lock:
            try:
                names = os.listdir(self.covers_dir)
            except OSError:
                return 0
            for name in names:
                if os.path.splitext(name)[1] not in MIME_BY_EXT:
                    continue
                try:
                    os.unlink(os.path.join(self.covers_dir, name))
                    removed += 1
                except OSError:
                    pass
        return removed

    def _prune(self) -> None:
        try:
            entries = [
                os.path.join(self.covers_dir, name)
                for name in os.listdir(self.covers_dir)
                if os.path.splitext(name)[1] in MIME_BY_EXT
            ]
        except OSError:
            return
        if len(entries) <= self.max_files:
            return
        entries_with_mtime: list[tuple[float, str]] = []
        for path in entries:
            try:
                entries_with_mtime.append((os.path.getmtime(path), path))
            except OSError:
                pass
        entries_with_mtime.sort(key=lambda item: item[0])
        for _, victim in entries_with_mtime[: len(entries_with_mtime) - self.max_files]:
            try:
                os.unlink(victim)
            except OSError:
                pass
