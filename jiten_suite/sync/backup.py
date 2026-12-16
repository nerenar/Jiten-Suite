"""Optional scheduled JSON vocabulary backups saved atomically per profile."""

from __future__ import annotations

import hashlib
import os
import re
import time
from datetime import datetime
from typing import Any, Callable

from ..client import JitenClient, address_problem
from ..covers import write_atomic
from ..settings import BACKUP_DAYS, Settings, clamp_backup_keep
from .snapshot import SnapshotStore

RETRY_BACKOFF = 300
BACKUP_PREFIX = "jiten-backup-"
BACKUP_SUFFIX = ".json"
_AUTO_BACKUP_RE = re.compile(r"^jiten-backup-\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?\.json$")
_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def profile_backup_dir(base_dir: str, profile_name: str) -> str:
    raw = (profile_name or "").strip()
    safe = _UNSAFE_CHARS.sub("_", raw).strip("._") or "default"
    reserved = safe.split(".")[0].lower() in _WINDOWS_RESERVED
    if raw and (safe != raw or reserved):
        suffix = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
        safe = f"_{safe}_{suffix}" if reserved else f"{safe}_{suffix}"
    return os.path.join(base_dir, safe)


def _target_path(folder: str, now: float) -> str:
    dt = datetime.fromtimestamp(now)
    candidate = os.path.join(folder, f"{BACKUP_PREFIX}{dt:%Y-%m-%d}{BACKUP_SUFFIX}")
    if not os.path.exists(candidate):
        return candidate
    return os.path.join(folder, f"{BACKUP_PREFIX}{dt:%Y-%m-%d_%H-%M-%S}{BACKUP_SUFFIX}")


def save_and_prune(folder: str, data: bytes, keep: int, now: float | None = None) -> str:
    keep = clamp_backup_keep(keep)
    os.makedirs(folder, exist_ok=True)
    target = _target_path(folder, time.time() if now is None else now)
    write_atomic(target, data)
    _prune(folder, keep)
    return target


def _prune(folder: str, keep: int) -> None:
    try:
        names = [n for n in os.listdir(folder) if _AUTO_BACKUP_RE.match(n)]
    except OSError:
        return
    if len(names) <= keep:
        return
    entries = []
    for name in names:
        path = os.path.join(folder, name)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        entries.append((mtime, name, path))
    entries.sort()
    for _, _, path in entries[:-keep]:
        try:
            os.remove(path)
        except OSError:
            pass


def _is_due(last_at: float, now: float, days: int) -> bool:
    if last_at <= 0:
        return True
    try:
        return (datetime.fromtimestamp(now).date() - datetime.fromtimestamp(last_at).date()).days >= days
    except (OverflowError, OSError, ValueError):
        return True


class AutoBackup:
    def __init__(
        self,
        store: SnapshotStore,
        backup_root: str,
        get_settings: Callable[[], Settings],
        get_profile_name: Callable[[], str],
        run_in_background: Callable[[Callable[[], Any], Callable[[Any], None], Callable[[Exception], None]], None],
        notify: Callable[[str], None] = lambda _msg: None,
        client_factory: Callable[[str, str], Any] = JitenClient,
        now: Callable[[], float] = time.time,
        anki_closing: Callable[[], bool] = lambda: False,
        paused_for_key: Callable[[], bool] = lambda: False,
        on_updated: Callable[[], None] = lambda: None,
        get_profile_gen: Callable[[], int] = lambda: 0,
    ):
        self.store = store
        self.backup_root = backup_root
        self.get_settings = get_settings
        self.get_profile_name = get_profile_name
        self.run_in_background = run_in_background
        self.notify = notify
        self.client_factory = client_factory
        self.now = now
        self.anki_closing = anki_closing
        self.paused_for_key = paused_for_key
        self.on_updated = on_updated
        self.get_profile_gen = get_profile_gen
        self.running = False

    def folder(self) -> str:
        return profile_backup_dir(self.backup_root, self.get_profile_name())

    def _state_key(self, profile: str | None = None) -> str:
        return f"{profile or self.get_profile_name()}|backup"

    def status(self) -> dict:
        state = self.store.get_meta(self._state_key())
        if state.get("key_id") and state["key_id"] != self.get_settings().account_key_id:
            return {}
        return state

    def maybe_run(self) -> bool:
        """Starts a background backup if enabled and due. Returns True when a backup is started."""
        if self.running or self.anki_closing() or self.paused_for_key():
            return False
        settings = self.get_settings()
        days = BACKUP_DAYS.get(settings.auto_backup, 0)
        if (
            not settings.setup_done
            or not settings.sync_enabled
            or days <= 0
            or not settings.api_key
            or address_problem(settings.base_url)
        ):
            return False

        now = self.now()
        key_id = settings.account_key_id
        state = self.store.get_meta(self._state_key())
        if state.get("key_id") in (None, "", key_id):
            if not _is_due(float(state.get("last_at", 0) or 0), now, days):
                return False
            if state.get("last_error") and now - float(state.get("last_attempt", 0) or 0) < RETRY_BACKOFF:
                return False

        profile = self.get_profile_name()
        gen = self.get_profile_gen()
        folder = profile_backup_dir(self.backup_root, profile)
        keep = clamp_backup_keep(settings.backup_keep)
        client = self.client_factory(settings.base_url, settings.api_key)
        self.running = True

        def fetch_and_save() -> str:
            data = client.export()
            if gen != self.get_profile_gen():
                return ""
            return save_and_prune(folder, data, keep, now=now)

        def on_ok(path: str) -> None:
            self.running = False
            if not path or self.anki_closing() or gen != self.get_profile_gen():
                return
            try:
                self.store.set_meta(self._state_key(profile), {
                    "key_id": key_id,
                    "last_at": now,
                    "last_file": os.path.basename(path),
                    "last_error": "",
                })
            except Exception:  # noqa: BLE001
                return
            self.on_updated()

        def on_fail(error: Exception) -> None:
            self.running = False
            if self.anki_closing() or gen != self.get_profile_gen():
                return
            message = str(error)
            try:
                state_key = self._state_key(profile)
                prev = self.store.get_meta(state_key)
                if prev.get("key_id") != key_id:
                    prev = {}  # never carry over another account's last_at / last_file
                prev["key_id"] = key_id
                prev["last_attempt"] = now
                prev["last_error"] = message
                self.store.set_meta(state_key, prev)
            except Exception:  # noqa: BLE001
                return
            self.on_updated()
            if isinstance(error, OSError) and profile == self.get_profile_name():
                self.notify(f"Jiten auto-backup failed: {message}")

        try:
            self.run_in_background(fetch_and_save, on_ok, on_fail)
        except Exception:
            self.running = False
            raise
        return True
